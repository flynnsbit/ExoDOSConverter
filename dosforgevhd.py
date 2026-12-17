"""Cross-platform ao486 VHD builder that shells out to dosforge.

Replaces the Linux-only template path in ``ao486vhd.Ao486VhdBuilder``
for greenfield packs: stage a C:\\ tree (GAMES + MYMENU + AUTOEXEC
launch script), size the VHD from the staged payload + buffer, then:

    dosforge create --custom-payload-path <vhd-root> ...

External media (cd/floppy/bootdisk) stays next to the VHD and is never
copied into the image.

Config keys (via conversionConf / conf-exo.conf):

* ``misterUseDosforge`` — ``true``/``false`` (default: true when
  dosforge is on PATH or ``misterDosforgeExecutable`` is set)
* ``misterDosforgeExecutable`` — absolute path to the dosforge binary
* ``misterBootMode`` — ``auto`` (default), ``msdos622``, ``msdos71``,
  ``freedos``, ...
* ``misterDosInstallProfile`` — ``minimal`` or ``full`` (default full)
* ``misterDosforgeBootAssets`` — optional dosassets path override
* ``misterSaveBufferMiB`` — extra free space for saves (default 64)
* ``misterSaveBufferPercent`` — optional percent of staged bytes, on top
  of the MiB knob. Unset leaves existing packs on the 64 MiB behavior.

Falls back to the caller when dosforge is unavailable (see
``exoconverter`` wiring).
"""

from __future__ import annotations

import math
import os
import re
import shutil
import struct
import subprocess
import tempfile

import ao486vhd
import mymenupacker
import util


# FAT16 practical payload ceiling before promoting to FAT32 (Decision #8).
_FAT16_SOFT_CAP_BYTES = int(1.9 * 1024 * 1024 * 1024)
# Rough size of a full MS-DOS 6.22 / FreeDOS install on the VHD.
_DOS_SYSTEM_ESTIMATE_BYTES = 32 * 1024 * 1024
# Minimum VHD size dosforge will accept for a useful disk.
_MIN_VHD_BYTES = 64 * 1024 * 1024

# Support zips / game trees must never clobber dosforge-installed system
# files. A 0-byte COMMAND.COM from "(Manually Added Games).zip" was observed
# wiping the real COMMAND.COM after custom-payload copy.
_PROTECTED_ROOT_SYSTEM_FILES = frozenset({
    "COMMAND.COM",
    "IO.SYS",
    "MSDOS.SYS",
    "IBMBIO.COM",
    "IBMDOS.COM",
    "KERNEL.SYS",
    "CONFIG.SYS",
    "FDCONFIG.SYS",
    "FDAUTO.BAT",
    "AUTOEXEC.BAT",  # we write our own after this cleanup
})

# FreeDOS ships FDCONFIG.SYS + FDAUTO.BAT which take precedence over our
# Top300 CONFIG.SYS + AUTOEXEC.BAT. After payload install we remove them
# so the MiSTer menu boot path wins.
_FREEDOS_BOOT_OVERRIDE_FILES = frozenset({
    "FDCONFIG.SYS",
    "FDAUTO.BAT",
})


class DosforgeVhdBuilder:
    """Build a single bootable VHD via the dosforge CLI."""

    def __init__(self, scriptDir, outputDir, collectionVersion, logger, conversionConf=None):
        self.scriptDir = scriptDir
        self.outputDir = outputDir
        self.collectionVersion = collectionVersion
        self.logger = logger
        self.conversionConf = conversionConf if conversionConf is not None else dict()
        # Reuse staging / naming / media-move helpers from the template builder.
        self._helper = ao486vhd.Ao486VhdBuilder(
            scriptDir, outputDir, collectionVersion, logger, conversionConf
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    def isAvailable(conversionConf=None):
        """Return True when a dosforge binary can be resolved."""
        conf = conversionConf if conversionConf is not None else {}
        return DosforgeVhdBuilder._resolveExecutable(conf) is not None

    @staticmethod
    def shouldUse(conversionConf=None):
        """Honor misterUseDosforge flag; default true when binary exists."""
        conf = conversionConf if conversionConf is not None else {}
        flag = str(conf.get('misterUseDosforge', 'auto')).strip().lower()
        if flag in ('0', 'false', 'no', 'off'):
            return False
        if flag in ('1', 'true', 'yes', 'on'):
            return DosforgeVhdBuilder.isAvailable(conf)
        # auto
        return DosforgeVhdBuilder.isAvailable(conf)

    def build(self):
        dosforgeBin = self._resolveExecutable(self.conversionConf)
        if dosforgeBin is None:
            self.logger.log(
                '  <ERROR> dosforge binary not found. Set misterDosforgeExecutable '
                'in conf or install dosforge on PATH.',
                self.logger.ERROR,
            )
            return False

        gamesDir = os.path.join(self.outputDir, 'games')
        if not os.path.isdir(gamesDir):
            self.logger.log(
                '  <ERROR> games/ folder is missing, cannot build ao486 VHD',
                self.logger.ERROR,
            )
            return False

        gameFolders = sorted(
            folder
            for folder in os.listdir(gamesDir)
            if os.path.isdir(os.path.join(gamesDir, folder))
        )
        if not gameFolders:
            self.logger.log(
                '  <ERROR> No converted game folders were found in games/',
                self.logger.ERROR,
            )
            return False

        # MyMenu is the shipping default: even a single selected game boots
        # into MyMenu so README.ANS previews and autorun.bat work as on multi
        # packs. Set misterLauncher=none for the old "boot straight into game"
        # single-game shortcut.
        launcher = str(
            self.conversionConf.get('misterLauncher', 'mymenu') or 'mymenu'
        ).strip().lower()
        if launcher in ('none', 'single') and len(gameFolders) == 1:
            mode = 'single'
        else:
            mode = 'multi'
        self.logger.log(
            '  Preparing ao486 VHD via dosforge in %s mode (%i game(s), launcher=%s)'
            % (mode, len(gameFolders), launcher)
        )

        try:
            # Stage on the same large filesystem as the pack output — never on
            # /tmp (often a small tmpfs). Large multi-game packs exceed /tmp.
            stagingParent = str(
                self.conversionConf.get('misterStagingDir', '') or ''
            ).strip()
            if not stagingParent:
                stagingParent = os.path.join(self.outputDir, '.edc-staging')
            os.makedirs(stagingParent, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix='edc-dosforge-', dir=stagingParent
            ) as tempDir:
                stagingRoot = os.path.join(tempDir, 'vhd-root')
                os.makedirs(stagingRoot, exist_ok=True)

                # Stage GAMES + MYMENU + support zips + AUTORUN_EDC.BAT
                self._helper.__buildStagingTree__(stagingRoot, gameFolders, mode)
                # Top300-style C:\DRIVERS (+ QEMM/DOS supplements) for CONFIG/AUTOEXEC.
                includeQemm = str(
                    self.conversionConf.get('misterIncludeQemm', 'true') or 'true'
                ).strip().lower() not in ('0', 'false', 'no', 'off')
                mymenupacker.extractBootC(
                    stagingRoot,
                    self.scriptDir,
                    self.logger,
                    includeQemm=includeQemm,
                )
                # Drop anything that would overwrite dosforge OS bootstrap.
                self._stripProtectedRootSystemFiles(stagingRoot)

                stagedBytes, requiredFree = self._helper.__calculateRequiredFreeBytes__(
                    stagingRoot
                )
                # Resolve boot-mode/FAT before generating CONFIG/AUTOEXEC so
                # version-aware rules match dosforge create.
                sizeBytes, fatFormat, bootMode = self._pickSizeAndFormat(
                    stagedBytes, requiredFree
                )
                self._writeRootBootFiles(stagingRoot, mode)

                buildName = self._helper.__resolveBuildName__(mode, gameFolders)
                buildOutputDir = self._helper.__createBuildOutputDir__(buildName)
                vhdPath = self._helper.__buildOutputVhdPath__(buildOutputDir, buildName)
                self._helper.__prepareExternalMediaForBuild__(buildOutputDir)

                if os.path.exists(vhdPath):
                    os.remove(vhdPath)

                sizeArg = self._formatSizeArg(sizeBytes)
                self.logger.log(
                    '  dosforge create: size=%s format=%s boot-mode=%s payload=%s'
                    % (
                        sizeArg,
                        fatFormat,
                        bootMode,
                        self._helper.__formatBytes__(stagedBytes),
                    )
                )

                self._runDosforgeCreate(
                    dosforgeBin=dosforgeBin,
                    vhdPath=vhdPath,
                    sizeArg=sizeArg,
                    fatFormat=fatFormat,
                    bootMode=bootMode,
                    payloadDir=stagingRoot,
                )

                if bootMode in ('freedos', 'msdos71', 'pcdos71'):
                    self._stripFreedosBootOverrides(dosforgeBin, vhdPath)

                self.logger.log('  ao486 VHD created: %s' % vhdPath)
                self.logger.log('  ao486 pack directory: %s' % buildOutputDir)
                return True
        except RuntimeError as err:
            self.logger.log(
                '  <ERROR> dosforge VHD build failed: %s' % err, self.logger.ERROR
            )
            return False

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _resolveExecutable(conversionConf):
        configured = str(conversionConf.get('misterDosforgeExecutable', '') or '').strip()
        if configured:
            if os.path.isfile(configured) and os.access(configured, os.X_OK):
                return configured
            # Still allow non-executable-bit on Windows.
            if os.path.isfile(configured):
                return configured
        which = shutil.which('dosforge')
        if which:
            return which
        # Sibling checkout heuristics (Linux + Windows layouts).
        scriptGuesses = [
            os.path.join(os.path.dirname(os.path.dirname(__file__)), 'dosforge', 'dosforge'),
            os.path.expanduser('~/Projects/dosforge/.venv/bin/dosforge'),
        ]
        for guess in scriptGuesses:
            if os.path.isfile(guess):
                return guess
        return None

    def _stripProtectedRootSystemFiles(self, stagingRoot):
        """Remove root files that must come from dosforge, not support zips."""
        try:
            names = os.listdir(stagingRoot)
        except OSError:
            return
        for name in names:
            if name.upper() not in _PROTECTED_ROOT_SYSTEM_FILES:
                continue
            path = os.path.join(stagingRoot, name)
            if not os.path.isfile(path):
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                size = -1
            self.logger.log(
                '  stripping payload root system file %s (%s bytes) so dosforge OS install wins'
                % (name, size)
            )
            try:
                os.remove(path)
            except OSError as exc:
                self.logger.log(
                    '  <WARNING> could not remove %s: %s' % (path, exc),
                    self.logger.WARNING,
                )

    def _audioMode(self) -> str:
        """sb | gus from conversionConf (misterAudio / misterPreferGus)."""
        raw = str(self.conversionConf.get('misterAudio', '') or '').strip().lower()
        if raw in ('gus', 'gravis', 'ultrasound', 'ultrasnd', 'sb', 'soundblaster', 'blaster'):
            if raw in ('gus', 'gravis', 'ultrasound', 'ultrasnd'):
                return 'gus'
            return 'sb'
        prefer = str(self.conversionConf.get('misterPreferGus', 'false')).strip().lower()
        if prefer in ('1', 'true', 'yes', 'on'):
            return 'gus'
        return 'sb'

    def _packTarget(self) -> str:
        """mister | picomem | picogus | picoide."""
        raw = str(self.conversionConf.get('misterTarget', '') or '').strip().lower()
        if raw in ('mister', 'picomem', 'picogus', 'picoide'):
            return raw
        return 'mister'

    def _packBootMode(self) -> str:
        """Resolved dosforge boot-mode (never 'auto' after pick)."""
        raw = str(self.conversionConf.get('misterBootMode', 'auto') or 'auto').strip().lower()
        if raw and raw != 'auto':
            return raw
        return 'msdos622'

    def _applyAudioModeToAutoexec(self, autoexecBytes: bytes) -> bytes:
        """Rewrite AUTOEXEC audio + hardware block for SB/GUS and pack target."""
        mode = self._audioMode()
        target = self._packTarget()
        try:
            # Prefer packcli helper when running from ExoDOSConverter tree.
            sys_path_root = self.scriptDir
            if sys_path_root not in __import__('sys').path:
                __import__('sys').path.insert(0, sys_path_root)
            from packcli.audio_autoexec import apply_audio_mode
        except Exception as exc:
            self.logger.log(
                '  <WARNING> audio AUTOEXEC patch unavailable: %s' % exc,
                self.logger.WARNING,
            )
            return autoexecBytes
        text = autoexecBytes.decode('ascii', errors='replace')
        new = apply_audio_mode(text, mode, target=target)
        new = new.replace('\r\n', '\n').replace('\n', '\r\n')
        self.logger.log('  AUTOEXEC audio mode: %s target: %s' % (mode, target))
        return new.encode('ascii', errors='replace')

    def _applyTargetToConfigSys(self, configBytes: bytes) -> bytes:
        """Inject native CD DEVICE lines (e.g. CDMKE) when target needs them."""
        target = self._packTarget()
        try:
            sys_path_root = self.scriptDir
            if sys_path_root not in __import__('sys').path:
                __import__('sys').path.insert(0, sys_path_root)
            from packcli.audio_autoexec import apply_config_sys_target
        except Exception as exc:
            self.logger.log(
                '  <WARNING> CONFIG.SYS target patch unavailable: %s' % exc,
                self.logger.WARNING,
            )
            return configBytes
        text = configBytes.decode('ascii', errors='replace')
        new = apply_config_sys_target(text, target)
        new = new.replace('\r\n', '\n').replace('\n', '\r\n')
        if target in ('picogus', 'picoide'):
            self.logger.log('  CONFIG.SYS: CDMKE.SYS for target %s' % target)
        return new.encode('ascii', errors='replace')

    def _writeRootBootFiles(self, stagingRoot, mode):
        """Write version-aware CONFIG.SYS + AUTOEXEC.BAT for the pack.

        Uses ``packcli.boot_rules`` so only directives valid for the selected
        dosforge boot-mode are emitted, maximizing conventional memory
        (DOS=HIGH/UMB, DEVICEHIGH/LOADHIGH, or QEMM when needed).

        Critical: never CALL a long-named bat before LFN is loaded when LFN
        is used — MS-DOS 6.22 without LFN will not find long names.
        """
        bootMode = self._packBootMode()
        audio = self._audioMode()
        target = self._packTarget()
        includeQemm = str(
            self.conversionConf.get('misterIncludeQemm', 'true') or 'true'
        ).strip().lower() not in ('0', 'false', 'no', 'off')
        launcher = 'single' if mode == 'single' else str(
            self.conversionConf.get('misterLauncher', 'mymenu') or 'mymenu'
        )

        try:
            import sys as _sys

            if self.scriptDir not in _sys.path:
                _sys.path.insert(0, self.scriptDir)
            from packcli.boot_rules import render_boot_files

            configBytes, autoexecBytes = render_boot_files(
                bootMode,
                audio=audio,
                target=target,
                include_qemm=includeQemm,
                launcher=launcher,
            )
            self.logger.log(
                '  Installing pack CONFIG.SYS / AUTOEXEC.BAT '
                '(dos=%s audio=%s target=%s launcher=%s)'
                % (bootMode, audio, target, launcher)
            )
            with open(os.path.join(stagingRoot, 'CONFIG.SYS'), 'wb') as fh:
                fh.write(configBytes)
            with open(os.path.join(stagingRoot, 'AUTOEXEC.BAT'), 'wb') as fh:
                fh.write(autoexecBytes)
            return
        except Exception as exc:
            self.logger.log(
                '  <WARNING> boot_rules render failed (%s); falling back to boot-c templates'
                % exc,
                self.logger.WARNING,
            )

        # Fallback: legacy boot-c.zip templates + audio patch
        configBytes = mymenupacker.bootCTemplateBytes(self.scriptDir, 'CONFIG.SYS')
        autoexecBytes = mymenupacker.bootCTemplateBytes(self.scriptDir, 'AUTOEXEC.BAT')
        if configBytes:
            configBytes = self._applyTargetToConfigSys(configBytes)
            with open(os.path.join(stagingRoot, 'CONFIG.SYS'), 'wb') as fh:
                fh.write(configBytes)
        if autoexecBytes:
            autoexecBytes = self._applyAudioModeToAutoexec(autoexecBytes)
            with open(os.path.join(stagingRoot, 'AUTOEXEC.BAT'), 'wb') as fh:
                fh.write(autoexecBytes)

    def _pickSizeAndFormat(self, stagedBytes, requiredFree):
        """Return (size_bytes, fat_format, boot_mode)."""
        confMode = str(self.conversionConf.get('misterBootMode', 'auto') or 'auto').strip().lower()
        bufferMiB = self.conversionConf.get('misterSaveBufferMiB', 64)
        try:
            bufferBytes = int(bufferMiB) * 1024 * 1024
        except (TypeError, ValueError):
            bufferBytes = 64 * 1024 * 1024

        # requiredFree already includes growth/copy/FAT safety from ao486vhd.
        # Add DOS system estimate, then the save-buffer top-up.
        base = int(requiredFree) + _DOS_SYSTEM_ESTIMATE_BYTES
        builtinGrowth = getattr(self._helper, 'GROWTH_BUFFER_BYTES', 50 * 1024 * 1024)
        try:
            import sys as _sys

            if self.scriptDir not in _sys.path:
                _sys.path.insert(0, self.scriptDir)
            from packcli.headroom import extra_save_bytes

            base += extra_save_bytes(
                stagedBytes,
                bufferMiB,
                self.conversionConf.get('misterSaveBufferPercent'),
                builtinGrowth,
            )
        except Exception:
            if bufferBytes > builtinGrowth:
                base += bufferBytes - builtinGrowth

        sizeBytes = max(_MIN_VHD_BYTES, int(math.ceil(base / (1024 * 1024.0)) * 1024 * 1024))

        try:
            import sys as _sys

            if self.scriptDir not in _sys.path:
                _sys.path.insert(0, self.scriptDir)
            from packcli.boot_rules import resolve_boot_and_fat

            bootMode, fatFormat = resolve_boot_and_fat(
                confMode or 'auto',
                size_bytes=sizeBytes,
                fat16_cap=_FAT16_SOFT_CAP_BYTES,
            )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        except Exception:
            # Fallback if packcli unavailable
            if confMode not in ('', 'auto'):
                bootMode = confMode
                fatFormat = (
                    'fat32'
                    if bootMode in ('msdos71', 'freedos', 'pcdos71')
                    and sizeBytes > 512 * 1024 * 1024
                    else 'fat16'
                )
            elif sizeBytes > _FAT16_SOFT_CAP_BYTES:
                bootMode, fatFormat = 'msdos71', 'fat32'
            else:
                bootMode, fatFormat = 'msdos622', 'fat16'

        # Persist resolved mode so CONFIG/AUTOEXEC generation matches create
        self.conversionConf['misterBootMode'] = bootMode
        self.logger.log(
            '  Boot plan: dos=%s format=%s size=%s'
            % (bootMode, fatFormat, self._helper.__formatBytes__(sizeBytes))
        )
        return sizeBytes, fatFormat, bootMode

    @staticmethod
    def _formatSizeArg(sizeBytes):
        mib = int(math.ceil(sizeBytes / (1024.0 * 1024.0)))
        if mib >= 1024 and mib % 1024 == 0:
            return '%dG' % (mib // 1024)
        return '%dM' % mib

    # boot-mode → subdirectory under dosassets/ (dosforge expects Disk*.img there)
    _BOOT_MODE_ASSET_SUBDIR = {
        'msdos622': 'msdos622',
        'msdos71': 'msdos71',
        'msdos6': 'msdos6',
        'msdos5': 'msdos5',
        'msdos33': 'msdos33',
        'msdos331': 'msdos331',
        'freedos': 'freedos',
        'pcdos7': 'pcdos7',
        'pcdos71': 'pcdos71',
        'compaq331': 'compaq331',
        'compaq2': 'compaq2',
        'compaq3': 'compaq3',
        'pcdos3': 'pcdos3',
        'pcdos5': 'pcdos5',
        'drdos6': 'drdos6',
        'drdos7': 'drdos7',
        '4dos': '4dos',
    }

    def _discoverDosassetsRoot(self):
        """Find dosassets root: conf → env → sibling dosforge checkout.

        Layout expected::

            <root>/msdos622/Disk1.img
            <root>/freedos/...
        """
        candidates = []
        conf = str(
            self.conversionConf.get('misterDosforgeBootAssets', '') or ''
        ).strip()
        if conf:
            candidates.append(os.path.expanduser(conf))
        envRoot = (os.environ.get('DOSFORGE_DOSASSETS_DIR') or '').strip()
        if envRoot:
            candidates.append(os.path.expanduser(envRoot))
        envAlt = (os.environ.get('MISTER_DOSASSETS') or '').strip()
        if envAlt:
            candidates.append(os.path.expanduser(envAlt))

        scriptRoot = os.path.abspath(self.scriptDir)
        # Sibling of ExoDOSConverter: ~/Projects/dosforge/dosassets
        candidates.extend(
            [
                os.path.join(os.path.dirname(scriptRoot), 'dosforge', 'dosassets'),
                os.path.normpath(
                    os.path.join(scriptRoot, '..', 'dosforge', 'dosassets')
                ),
                os.path.expanduser('~/Projects/dosforge/dosassets'),
                os.path.expanduser('~/.dosforge/dosassets'),
            ]
        )

        def _normalize_root(path):
            """Accept dosassets root, a mode subdir (…/msdos622, …/w95), or a direct boot image file."""
            path = os.path.normpath(os.path.abspath(path))
            if os.path.isfile(path):
                lower = os.path.basename(path).lower()
                if lower == 'kernel.sys' or lower.endswith(
                    ('.img', '.ima', '.vhd', '.zip', '.7z', '.cab')
                ):
                    path = os.path.dirname(path)
                else:
                    return None
            if not os.path.isdir(path):
                return None
            base = os.path.basename(path).lower()
            # User pointed at msdos622/, freedos/, or w95/ directly
            known_mode_dirs = set(self._BOOT_MODE_ASSET_SUBDIR.values()) | {'w95'}
            if base in known_mode_dirs:
                parent = os.path.dirname(path)
                other_siblings = {'freedos', 'msdos622', 'msdos71', 'w95'} - {base}
                if os.path.basename(parent).lower() == 'dosassets' or any(
                    os.path.isdir(os.path.join(parent, sib)) for sib in other_siblings
                ):
                    return parent
                # Standalone mode directory (e.g. ~/Downloads/w95): keep path itself.
                return path
            # Looks like dosassets root if it has known subdirs or readme
            for sub in ('msdos622', 'freedos', 'msdos71', 'w95', 'msdos5'):
                if os.path.isdir(os.path.join(path, sub)):
                    return path
            if os.path.isfile(os.path.join(path, 'readme.txt')):
                return path
            # Accept any existing dir as last resort (e.g. extracted Win95 OSR2 floppy set)
            return path

        for c in candidates:
            if not c:
                continue
            root = _normalize_root(c)
            if root:
                return root
        return None

    @staticmethod
    def _dirHasBootImage(path):
        """Return True if path contains a floppy/boot disk image or FreeDOS KERNEL.SYS."""
        if not os.path.isdir(path):
            return False
        try:
            for entry in os.listdir(path):
                lower = entry.lower()
                if lower == 'kernel.sys' or lower.endswith(('.img', '.ima', '.vhd', '.zip', '.7z', '.cab')):
                    full = os.path.join(path, entry)
                    if os.path.isfile(full) and os.path.getsize(full) > 0:
                        return True
        except OSError:
            return False
        return False

    def _resolveDosassetsForBootMode(self, bootMode):
        """Return (assets_root, path_for_--boot-assets-path).

        dosforge's ``--boot-assets-path`` must point at the **mode directory**
        that contains the actual install image (e.g. ``…/dosassets/msdos622``
        or ``…/dosassets/w95`` for ``msdos71``).  If a mode dir only holds a
        skeleton ``readme.txt`` while ``w95/Boot.img`` holds the real image,
        prefer the directory that actually contains boot media.
        """
        root = self._discoverDosassetsRoot()
        if not root:
            return None, None
        mode = (bootMode or '').strip().lower()
        if mode == 'msdos71':
            for sub in ('w95', 'msdos71'):
                candidate = os.path.join(root, sub)
                if self._dirHasBootImage(candidate):
                    return root, candidate
            # User pointed directly at a folder containing Boot.img / Disk*.img
            # (e.g. extracted "Microsoft Windows 95B (4.00.1111.osr2) (3.5)").
            if self._dirHasBootImage(root):
                return root, root
            # Also check one level down for an extracted Win95 / OSR2 / DOS 7.1 folder.
            try:
                for entry in sorted(os.listdir(root)):
                    lower = entry.lower()
                    if any(
                        tok in lower
                        for tok in ('w95', 'win95', 'windows 95', 'osr2', 'msdos71', 'dos71')
                    ):
                        candidate = os.path.join(root, entry)
                        if self._dirHasBootImage(candidate):
                            return root, candidate
            except OSError:
                pass
            # Neither subdir nor root has an image; let dosforge resolve via DOSFORGE_DOSASSETS_DIR.
            return root, None
        sub = self._BOOT_MODE_ASSET_SUBDIR.get(mode)
        if sub:
            modePath = os.path.join(root, sub)
            if self._dirHasBootImage(modePath):
                return root, modePath
            if self._dirHasBootImage(root):
                return root, root
            if os.path.isdir(modePath):
                return root, modePath
        # Mode subdir missing: pass root and hope, or freedos fallback
        freedos = os.path.join(root, 'freedos')
        if mode in ('auto', '') and os.path.isdir(freedos):
            return root, freedos
        return root, root if os.path.isdir(root) else None

    def _runDosforgeCreate(
        self,
        *,
        dosforgeBin,
        vhdPath,
        sizeArg,
        fatFormat,
        bootMode,
        payloadDir,
    ):
        # Default full so C:\DOS\HIMEM.SYS exists for DOSLFN / MyMenu.
        profile = str(
            self.conversionConf.get('misterDosInstallProfile', 'full') or 'full'
        ).strip().lower()
        if profile not in ('minimal', 'full'):
            profile = 'full'

        # Apply pattern-verified real-hardware binary compatibility patches
        # (e.g. FIFA 94 Phar Lap CPUID/SMC fix, TIM 1 SX.OVL IRQ12 PS/2 mouse fix)
        self._applyRealHardwareGamePatches(payloadDir)

        cmd = [
            dosforgeBin,
            'create',
            '--path', vhdPath,
            '--media-type', 'vhd',
            '--size', sizeArg,
            '--format', fatFormat,
            '--boot-mode', bootMode,
            '--dos-install-profile', profile,
            '--custom-payload-path', payloadDir,
            '--label', 'EXODOS',
            '--overwrite',
        ]

        env = os.environ.copy()
        assetsRoot, assetsModePath = self._resolveDosassetsForBootMode(bootMode)
        if assetsRoot:
            # dosforge looks for Disk1.img *inside* the path we pass — so for
            # msdos622 we must pass .../dosassets/msdos622, not the parent root.
            # Also set DOSFORGE_DOSASSETS_DIR so bare-name fallbacks work.
            env['DOSFORGE_DOSASSETS_DIR'] = assetsRoot
            if assetsModePath:
                cmd.extend(['--boot-assets-path', assetsModePath])
            self.logger.log(
                '  Using dosassets root: %s (boot-mode path: %s)'
                % (assetsRoot, assetsModePath or '(auto)')
            )
        else:
            self.logger.log(
                '  <WARNING> no dosassets found (env/config/sibling); '
                'dosforge may fail to install DOS',
                self.logger.WARNING,
            )

        self.logger.log('  Running: %s' % ' '.join(cmd))
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                env=env,
            )
        except FileNotFoundError as exc:
            raise RuntimeError('Failed to execute dosforge: %s' % exc) from exc

        if result.stdout:
            for line in result.stdout.strip().splitlines()[-20:]:
                self.logger.log('    [dosforge] %s' % line)
        if result.returncode != 0:
            err = (result.stderr or result.stdout or '').strip()
            raise RuntimeError(
                'dosforge create failed (exit %s)%s'
                % (result.returncode, ': ' + err if err else '')
            )

        if not os.path.isfile(vhdPath):
            raise RuntimeError('dosforge reported success but VHD is missing: %s' % vhdPath)

        if str(fatFormat).lower() == 'fat32':
            self._fixFat32FsInfo(vhdPath)

        # Stage root-level 8.3 pointer files (e.g. TIE Fighter Collector's CD `C:\TIE.CD`)
        self._stageRootPointerFiles(vhdPath, payloadDir, fatFormat)

    def _applyRealHardwareGamePatches(self, payloadDir):
        """Apply strict pattern-verified binary fixes for known real-hardware
        MiSTer AO486 / z486 / PS/2 mouse bugs, always preserving an `.ORG` backup.
        """
        games_dir = os.path.join(payloadDir, 'GAMES')
        games_dir = os.path.join(payloadDir, 'GAMES')
        if not os.path.isdir(games_dir):
            return

        # 1) FIFA International Soccer (1994) — Phar Lap TNT SMC/CPUID loader fix
        #    (TeleTubby666/FIFA-Fixer Site A + Site B: fixes CS:EIP 000Fh:000AC0E7h
        #    memory protection fault on AO486, z486, Cyrix, and AMD K6).
        fifa_site_b = bytes.fromhex('0fa280e40f80fc047410')
        # 2) The Incredible Machine (1993) — Dynamix SX.OVL IRQ probe cleanup bug
        #    (MOV CS:[0074h],0021h placed after IRQ 7 & 5 restores, writing master PIC
        #    mask 0xB0 into slave PIC 0xA1 and masking PS/2 mouse IRQ 12).
        tim1_old = bytes.fromhex(
            'b007bbb1072e8a26bc070ee857fb'
            'b005bbad072e8a26bb070ee849fb'
            '2ec70674002100'
        )
        tim1_new = bytes.fromhex(
            '2ec70674002100'
            'b007bbb1072e8a26bc070ee850fb'
            'b005bbad072e8a26bb070ee842fb'
        )

        for root, _, files in os.walk(games_dir):
            for fn in files:
                low = fn.lower()
                if low == 'fifa.exe':
                    fpath = os.path.join(root, fn)
                    try:
                        data = open(fpath, 'rb').read()
                        pos_b = data.find(fifa_site_b)
                        if pos_b >= 0:
                            # Site B '74' is at pos_b + 8; Site A is always +0x99 ahead
                            jz_off = pos_b + 8
                            pos_a = jz_off + 0x99
                            if (
                                pos_a + 11 <= len(data)
                                and data[pos_a:pos_a + 2] == b'\x89\x0d'
                                and data[pos_a + 6:pos_a + 11] == b'\x05\xa5\xa5\xa5\xa5'
                            ):
                                bak = os.path.join(root, 'FIFA.ORG')
                                if not os.path.exists(bak):
                                    shutil.copy2(fpath, bak)
                                patched = bytearray(data)
                                patched[jz_off] = 0xEB
                                patched[pos_a:pos_a + 6] = b'\x90' * 6
                                with open(fpath, 'wb') as out_fh:
                                    out_fh.write(patched)
                                self.logger.log(
                                    '  Applied AO486/K6 7-byte loader patch to %s (backup: FIFA.ORG)'
                                    % os.path.relpath(fpath, payloadDir)
                                )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> FIFA.EXE patch skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'sx.ovl':
                    fpath = os.path.join(root, fn)
                    try:
                        data = open(fpath, 'rb').read()
                        pos = data.find(tim1_old)
                        if pos >= 0 and data.count(tim1_old) == 1:
                            bak = os.path.join(root, 'SX.ORG')
                            if not os.path.exists(bak):
                                shutil.copy2(fpath, bak)
                            patched = bytearray(data)
                            patched[pos:pos + len(tim1_old)] = tim1_new
                            with open(fpath, 'wb') as out_fh:
                                out_fh.write(patched)
                            self.logger.log(
                                '  Applied Dynamix SX.OVL IRQ12 PS/2 mouse fix to %s (backup: SX.ORG)'
                                % os.path.relpath(fpath, payloadDir)
                            )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> SX.OVL patch skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'sound.cfg':
                    # Dark Sun II: Wake of the Ravager — Miles Real-Mode SOUND.CFG ships
                    # with SB Pro IRQ 5 (0x05) while AO486/MiSTer SB16 uses IRQ 7 (0x07),
                    # causing Mel Fatal Error #26 (DSP Detect Fail).
                    fpath = os.path.join(root, fn)
                    try:
                        data = open(fpath, 'rb').read()
                        ds2_sig = (
                            b'\x20\x02\x05\x00\x01\x00\x01\x00z\x00'
                            b'\x20\x02\x05\x00\x01\x00\x01\x00z\x00'
                            b'\x0b\x00sbp2fm.adv\x00\x00\x00\x00sbpdig.adv'
                        )
                        if len(data) <= 128 and data.startswith(ds2_sig):
                            bak = os.path.join(root, 'SOUND.ORG')
                            if not os.path.exists(bak):
                                shutil.copy2(fpath, bak)
                            patched = bytearray(data)
                            patched[2] = 0x07
                            patched[12] = 0x07
                            with open(fpath, 'wb') as out_fh:
                                out_fh.write(patched)
                            self.logger.log(
                                '  Applied Dark Sun II SOUND.CFG SB IRQ 5->7 fix to %s (backup: SOUND.ORG)'
                                % os.path.relpath(fpath, payloadDir)
                            )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> SOUND.CFG patch skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'mdo.cfg':
                    # Coktel Vision CD games (Gobliiins 1/2 CD) ship MDO.CFG with SB IRQ 5 at byte 10;
                    # update to IRQ 7 to match AO486/MiSTer SB16 (`SET BLASTER=A220 I7 D1 H5`).
                    fpath = os.path.join(root, fn)
                    try:
                        data = open(fpath, 'rb').read()
                        if len(data) == 41 and data[:12] == b'\x00\x00%\x00\x05@\x00\x01\x01\x00\x05\x00':
                            bak = os.path.join(root, 'MDO.ORG')
                            if not os.path.exists(bak):
                                shutil.copy2(fpath, bak)
                            patched = bytearray(data)
                            patched[10] = 0x07
                            with open(fpath, 'wb') as out_fh:
                                out_fh.write(patched)
                            self.logger.log(
                                '  Applied Coktel MDO.CFG SB IRQ 5->7 fix to %s (backup: MDO.ORG)'
                                % os.path.relpath(fpath, payloadDir)
                            )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> MDO.CFG patch skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'ultimaii.exe':
                    # Ultima II Upgrade (`upgrade/ULTIMAII.EXE`, 37344 bytes) has a corrupt DOS MZ
                    # file-size header (cblp=400, cp=100 -> 51088 bytes). DOSBox ignores the header
                    # mismatch, while real MS-DOS 7.1 INT 21h AH=4Bh rejects it with
                    # "Error launching Ultima II". Fix header to cblp=480, cp=73 (= 37344 bytes).
                    fpath = os.path.join(root, fn)
                    try:
                        sibs = {f.lower() for f in files}
                        if 'ultima2.com' in sibs:
                            data = open(fpath, 'rb').read()
                            if len(data) == 37344 and data[:2] == b'MZ':
                                cblp, cp = struct.unpack_from('<HH', data, 2)
                                hdr_sz = (cp - 1) * 512 + (cblp if cblp else 512)
                                if hdr_sz == 51088:
                                    bak = os.path.join(root, 'ULTIMAII.ORG')
                                    if not os.path.exists(bak):
                                        shutil.copy2(fpath, bak)
                                    patched = bytearray(data)
                                    struct.pack_into('<HH', patched, 2, 480, 73)
                                    with open(fpath, 'wb') as out_fh:
                                        out_fh.write(patched)
                                    self.logger.log(
                                        '  Applied Ultima II ULTIMAII.EXE MZ header size fix to %s (backup: ULTIMAII.ORG)'
                                        % os.path.relpath(fpath, payloadDir)
                                    )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> ULTIMAII.EXE patch skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'l2.rko':
                    # Lemmings 2: The Tribes (`L2.RKO`) calls DOS INT 25h (FAT16-only absolute
                    # sector read) in an infinite retry loop (`cd 25 73 03 9d eb d3 9d`) to
                    # checksum the boot sector. On MS-DOS 7.1 FAT32, INT 25h always returns CF=1,
                    # hanging the game forever after "bytes free". Patch `jnc +3` -> `jmp +3`.
                    fpath = os.path.join(root, fn)
                    try:
                        data = open(fpath, 'rb').read()
                        pat = b'\xcd\x25\x73\x03\x9d\xeb\xd3\x9d'
                        idx = data.find(pat)
                        if idx != -1:
                            bak = os.path.join(root, 'L2.ORG')
                            if not os.path.exists(bak):
                                shutil.copy2(fpath, bak)
                            patched = bytearray(data)
                            patched[idx + 2] = 0xeb
                            with open(fpath, 'wb') as out_fh:
                                out_fh.write(patched)
                            self.logger.log(
                                '  Applied Lemmings 2 L2.RKO FAT32 INT 25h fix to %s (backup: L2.ORG)'
                                % os.path.relpath(fpath, payloadDir)
                            )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> L2.RKO patch skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'bthorne.exe':
                    # Blackthorne (1994):
                    # 1) BTHORNE.EXE compares a live BIOS/hardware hash against DATA.DAT[1432]
                    #    (computed on DOSBox's BIOS) and locks out real hardware/MiSTer/QEMU.
                    # 2) Its Mode-X vsync frame-wait loop at img 0x0113 can spin with IF=0
                    #    under EMM386/QEMM V86 mode; emit `sti` before waiting on [0x5800].
                    # 3) Guard bthorne/run.bat's redundant 1.66 MB `copy .\sb16\*.* .` with
                    #    sb16.sel so default SoundBlaster launch does not stall copying over itself.
                    fpath = os.path.join(root, fn)
                    try:
                        data = open(fpath, 'rb').read()
                        pat_bios = bytes.fromhex('2b06782aa3782a5b50ffe3')
                        pat_wait = bytes.fromhex('833e0058007ff9c3')
                        if len(data) == 91536 and data[0xe82:0xe82 + len(pat_bios)] == pat_bios and data[0x313:0x313 + len(pat_wait)] == pat_wait:
                            bak = os.path.join(root, 'BTHORNE.ORG')
                            if not os.path.exists(bak):
                                shutil.copy2(fpath, bak)
                            patched = bytearray(data)
                            patched[0xe82:0xe86] = bytes.fromhex('33c09090')
                            patched[0x214:0x21d] = bytes.fromhex('fb833e0058007ff9c3')
                            patched[0x313:0x316] = bytes.fromhex('e9fefe')
                            with open(fpath, 'wb') as out_fh:
                                out_fh.write(patched)
                            self.logger.log(
                                '  Applied Blackthorne BTHORNE.EXE BIOS-lock & STI-vsync fix to %s (backup: BTHORNE.ORG)'
                                % os.path.relpath(fpath, payloadDir)
                            )
                        run_bat = os.path.join(root, 'run.bat')
                        if not os.path.isfile(run_bat):
                            run_bat = os.path.join(root, 'RUN.BAT')
                        if os.path.isfile(run_bat):
                            rb_raw = open(run_bat, 'rb').read()
                            if b'copy .\\sb16\\*.* .' in rb_raw and b'sb16.sel' not in rb_raw:
                                rb_new = (
                                    rb_raw
                                    .replace(
                                        b'copy .\\sb16\\*.* .',
                                        b'if not exist sb16.sel copy /y .\\sb16\\*.* .\r\n'
                                        b'if exist gus.sel del gus.sel\r\n'
                                        b'if exist sc55.sel del sc55.sel\r\n'
                                        b'if not exist sb16.sel echo sb16>sb16.sel'
                                    )
                                    .replace(
                                        b'copy .\\gus\\*.* .',
                                        b'if not exist gus.sel copy /y .\\gus\\*.* .\r\n'
                                        b'if exist sb16.sel del sb16.sel\r\n'
                                        b'if exist sc55.sel del sc55.sel\r\n'
                                        b'if not exist gus.sel echo gus>gus.sel'
                                    )
                                    .replace(
                                        b'copy .\\sc55\\*.* .',
                                        b'if not exist sc55.sel copy /y .\\sc55\\*.* .\r\n'
                                        b'if exist sb16.sel del sb16.sel\r\n'
                                        b'if exist gus.sel del gus.sel\r\n'
                                        b'if not exist sc55.sel echo sc55>sc55.sel'
                                    )
                                )
                                with open(run_bat, 'wb') as out_fh:
                                    out_fh.write(rb_new)
                                sel_path = os.path.join(root, 'sb16.sel')
                                if not os.path.exists(sel_path):
                                    with open(sel_path, 'wb') as out_fh:
                                        out_fh.write(b'sb16\r\n')
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> BTHORNE.EXE patch skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'univbe.drv':
                    # Flight Unlimited (1995) ships a DOSBox S3 Trio64-hardcoded UNIVBE.DRV
                    # that black-screens on real VBE 2.0 / AO486 / QEMU VGA adapters.
                    # Renaming it to UNIVBE.ORG lets flight.exe use native VESA cleanly.
                    fpath = os.path.join(root, fn)
                    try:
                        sibs = {f.lower() for f in files}
                        if 'flight.bat' in sibs and 'video.bat' in sibs:
                            bak = os.path.join(root, 'UNIVBE.ORG')
                            if not os.path.exists(bak):
                                os.rename(fpath, bak)
                            else:
                                os.remove(fpath)
                            self.logger.log(
                                '  Renamed DOSBox S3-specific %s -> UNIVBE.ORG for native VESA compatibility'
                                % os.path.relpath(fpath, payloadDir)
                            )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> UNIVBE.DRV rename skipped (%s): %s' % (fpath, exc),
                            self.logger.WARNING,
                        )
                elif low == 'ssg.exe':
                    # Super Solvers: Gizmos & Gadgets (1993) fails VGA autodetection on
                    # Bochs/SeaVGABIOS/AO486 unless launched with `-gv` (documented in READ_1ST.TXT).
                    try:
                        sibs = {f.lower() for f in files}
                        if 'gizmo000.dat' in sibs:
                            for sf in files:
                                if sf.lower() == '1_start.bat':
                                    sbat = os.path.join(root, sf)
                                    raw_sb = open(sbat, 'rb').read().strip()
                                    if raw_sb.lower() in (b'ssg', b'ssg.exe', b'call ssg', b'call ssg.bat'):
                                        with open(sbat, 'wb') as out_fh:
                                            out_fh.write(b'ssg.exe -gv -sb\r\n')
                                        self.logger.log(
                                            '  Applied Gizmos & Gadgets `-gv -sb` VGA force flag to %s'
                                            % os.path.relpath(sbat, payloadDir)
                                        )
                    except Exception as exc:
                        self.logger.log(
                            '  <WARNING> SSG 1_Start.bat patch skipped (%s): %s' % (root, exc),
                            self.logger.WARNING,
                        )

    def _stageRootPointerFiles(self, vhdPath, payloadDir, fatFormat):
        """Stage root-level 8.3 path pointer files (like LucasArts `C:\\TIE.CD`)
        when a game directory contains a `TIE.CD` single-line path file (e.g. `C:\\TIECD`).

        Because MiSTer packs place games under `C:\\GAMES\\<Game Name>\\`, the original
        eXoDOS root file `C:\\TIE.CD` ends up inside the game folder still pointing at
        `C:\\TIECD`, causing `TIECD\\TIE.EXE` to launch `INSTALL.EXE`. Writing the exact
        FAT 8.3 short path (`C:\\GAMES\\<SHORT>\\TIECD`, no spaces/newline) to `C:\\TIE.CD`
        fixes native DOS / MiSTer AO486 launch cleanly.
        """
        games_dir = os.path.join(payloadDir, 'GAMES')
        if not os.path.isdir(games_dir):
            return
        tie_games = []
        wc3_games = []
        hexendk_games = []
        epic_games = []
        priv2_games = []
        for entry in os.listdir(games_dir):
            gpath = os.path.join(games_dir, entry)
            tie_cd = os.path.join(gpath, 'TIE.CD')
            if os.path.isfile(tie_cd) and os.path.getsize(tie_cd) <= 128:
                raw = open(tie_cd, 'rb').read().strip().decode('ascii', errors='ignore')
                if raw.upper().startswith('C:\\'):
                    sub = raw[3:].strip('\\')
                    if sub and os.path.isdir(os.path.join(gpath, sub)):
                        tie_games.append((entry, sub))
            wc3_dir = os.path.join(gpath, 'WC3')
            wc3_cfg = os.path.join(wc3_dir, 'WC3.CFG')
            if os.path.isfile(wc3_cfg) and os.path.getsize(wc3_cfg) == 126:
                raw_wc3 = open(wc3_cfg, 'rb').read()
                if raw_wc3[76:83].lower() == b'c:\\wc3\\':
                    wc3_games.append((entry, 'WC3'))
            hexdk_loc = os.path.join(gpath, 'HEXENDK', 'LOCATION.STR')
            if os.path.isfile(hexdk_loc) and os.path.isdir(os.path.join(gpath, 'HEXEN')):
                loc_txt = open(hexdk_loc, 'rb').read().decode('latin-1', errors='ignore')
                if 'DIR=\\HEXEN' in loc_txt.upper():
                    hexendk_games.append((entry, 'HEXENDK/LOCATION.STR', 'HEXEN'))
            epic_ini = os.path.join(gpath, 'EPIC.INI')
            if os.path.isfile(epic_ini) and os.path.isdir(os.path.join(gpath, 'EPIC')):
                epic_games.append((entry, 'EPIC'))
            priv2_cfg = os.path.join(gpath, 'dark', 'DARK.CFG')
            if not os.path.isfile(priv2_cfg):
                priv2_cfg = os.path.join(gpath, 'DARK', 'DARK.CFG')
            if os.path.isfile(priv2_cfg):
                pdir = os.path.dirname(priv2_cfg)
                if any(f.lower() == 'vesa480.dll' for f in os.listdir(pdir)):
                    priv2_games.append((entry, os.path.basename(pdir)))
        if not (tie_games or wc3_games or hexendk_games or epic_games or priv2_games):
            return
        mdir_bin = shutil.which('mdir')
        mcopy_bin = shutil.which('mcopy')
        if not (mdir_bin and mcopy_bin):
            return
        try:
            with open(vhdPath, 'rb') as fh:
                mbr = fh.read(512)
            part_lba = 0
            for idx in range(4):
                ent = mbr[446 + idx * 16:462 + idx * 16]
                if ent[4] in (0x04, 0x06, 0x0B, 0x0C, 0x0E):
                    part_lba = struct.unpack_from('<I', ent, 8)[0]
                    break
            if part_lba == 0:
                return
            img_spec = '%s@@%d' % (vhdPath, part_lba * 512)
            out = subprocess.check_output([mdir_bin, '-i', img_spec, '::/GAMES'], text=True, errors='replace')
            def _find_short(gname):
                for ln in out.splitlines():
                    if gname in ln:
                        return ln.split()[0]
                return ''
            for gname, sub in tie_games:
                short_name = _find_short(gname)
                if not short_name:
                    continue
                target_path = ('C:\\GAMES\\%s\\%s' % (short_name, sub)).encode('ascii')
                with tempfile.NamedTemporaryFile('wb', delete=False) as tf:
                    tf.write(target_path)
                    tmp = tf.name
                try:
                    subprocess.run([mcopy_bin, '-o', '-i', img_spec, tmp, '::/TIE.CD'], check=True)
                    self.logger.log('  Staged root pointer C:\\TIE.CD -> %s' % target_path.decode('ascii'))
                finally:
                    os.unlink(tmp)
            for gname, sub in wc3_games:
                short_name = _find_short(gname)
                if not short_name:
                    continue
                new_field = ('c:\\games\\%s\\%s\\' % (short_name.lower(), sub.lower())).encode('ascii')
                if len(new_field) >= 50:
                    continue
                padded = new_field + b'\x00' * (50 - len(new_field))
                gpath = os.path.join(games_dir, gname, sub)
                rel_cfgs = ['WC3.CFG'] + [os.path.join(sd, 'WC3.CFG') for sd in ('sb16', 'mt32', 'sc55')]
                for rel_cfg in rel_cfgs:
                    src_cfg = os.path.join(gpath, rel_cfg)
                    if not os.path.isfile(src_cfg) or os.path.getsize(src_cfg) != 126:
                        continue
                    raw_cfg = bytearray(open(src_cfg, 'rb').read())
                    if raw_cfg[76:83].lower() != b'c:\\wc3\\':
                        continue
                    raw_cfg[76:126] = padded
                    with tempfile.NamedTemporaryFile('wb', delete=False) as tf:
                        tf.write(raw_cfg)
                        tmp = tf.name
                    try:
                        vhd_dest = '::/GAMES/%s/%s/%s' % (gname, sub, rel_cfg.replace(os.sep, '/'))
                        subprocess.run([mcopy_bin, '-o', '-i', img_spec, tmp, vhd_dest], check=True)
                    finally:
                        os.unlink(tmp)
                self.logger.log('  Patched WC3.CFG install path -> %s' % new_field.decode('ascii'))
            for gname, rel_loc, target_sub in hexendk_games:
                short_name = _find_short(gname)
                if not short_name:
                    continue
                src_loc = os.path.join(games_dir, gname, rel_loc.replace('/', os.sep))
                txt = open(src_loc, 'rb').read().decode('latin-1', errors='ignore')
                new_dir = '\\GAMES\\%s\\%s' % (short_name, target_sub)
                patched_txt = re.sub(r'(?im)^DIR=\\HEXEN\s*$', lambda _m: 'DIR=' + new_dir, txt)
                with tempfile.NamedTemporaryFile('wb', delete=False) as tf:
                    tf.write(patched_txt.encode('latin-1'))
                    tmp = tf.name
                try:
                    vhd_dest = '::/GAMES/%s/%s' % (gname, rel_loc)
                    subprocess.run([mcopy_bin, '-o', '-i', img_spec, tmp, vhd_dest], check=True)
                    self.logger.log('  Patched %s -> DIR=%s' % (rel_loc, new_dir))
                finally:
                    os.unlink(tmp)
            for gname, sub in epic_games:
                short_name = _find_short(gname)
                if not short_name:
                    continue
                ini_bytes = ('[EPIC]\r\nPINCD="C:\\GAMES\\%s\\%s\\"\r\n' % (short_name, sub)).encode('ascii')
                with tempfile.NamedTemporaryFile('wb', delete=False) as tf:
                    tf.write(ini_bytes)
                    tmp = tf.name
                try:
                    subprocess.run([mcopy_bin, '-o', '-i', img_spec, tmp, '::/EPIC.INI'], check=True)
                    self.logger.log('  Staged root pointer C:\\EPIC.INI -> C:\\GAMES\\%s\\%s' % (short_name, sub))
                finally:
                    os.unlink(tmp)
            for gname, sub in priv2_games:
                short_name = _find_short(gname)
                if not short_name:
                    continue
                src_cfg = os.path.join(games_dir, gname, sub, 'DARK.CFG')
                if not os.path.isfile(src_cfg):
                    continue
                lines = open(src_cfg, 'rb').read().decode('latin-1', errors='ignore').splitlines(keepends=True)
                if len(lines) >= 2 and lines[1].strip() in ('.', '.\\', 'C:\\DARK', 'c:\\dark'):
                    lines[1] = 'C:\\GAMES\\%s\\%s\r\n' % (short_name, sub.upper())
                    with tempfile.NamedTemporaryFile('wb', delete=False) as tf:
                        tf.write(''.join(lines).encode('latin-1'))
                        tmp = tf.name
                    try:
                        vhd_dest = '::/GAMES/%s/%s/DARK.CFG' % (gname, sub)
                        subprocess.run([mcopy_bin, '-o', '-i', img_spec, tmp, vhd_dest], check=True)
                        self.logger.log('  Patched Privateer 2 DARK.CFG -> C:\\GAMES\\%s\\%s' % (short_name, sub.upper()))
                    finally:
                        os.unlink(tmp)
            if str(fatFormat).lower() == 'fat32':
                self._fixFat32FsInfo(vhdPath)
        except Exception as exc:
            self.logger.log(
                '  <WARNING> root pointer staging skipped: %s' % exc,
                self.logger.WARNING,
            )

    def _fixFat32FsInfo(self, vhdPath):
        """Recompute valid FAT32 FSInfo free-cluster count after mtools population.

        mtools (mcopy/mdel) leaves FSI_Free_Count = 0xFFFFFFFF (unknown), which forces
        MS-DOS 7.1 to scan all 10,000+ FAT32 sectors on the first INT 21h AH=36h
        (GetDiskFreeSpace) or DIR call (~45s freeze on ao486 / QEMU).
        """
        try:
            with open(vhdPath, 'r+b') as fh:
                mbr = fh.read(512)
                if len(mbr) < 512 or mbr[510:512] != b'\x55\xaa':
                    return
                part_lba = 0
                for idx in range(4):
                    ent = mbr[446 + idx * 16:462 + idx * 16]
                    ptype = ent[4]
                    if ptype in (0x0B, 0x0C):
                        part_lba = struct.unpack_from('<I', ent, 8)[0]
                        break
                if part_lba == 0:
                    return
                part_off = part_lba * 512
                fh.seek(part_off)
                bpb = fh.read(512)
                if len(bpb) < 512 or bpb[82:87] != b'FAT32':
                    return
                bps = struct.unpack_from('<H', bpb, 11)[0]
                spc = bpb[13]
                rsvd = struct.unpack_from('<H', bpb, 14)[0]
                num_fats = bpb[16]
                tot_sec = struct.unpack_from('<I', bpb, 32)[0]
                fat_sz = struct.unpack_from('<I', bpb, 36)[0]
                fsinfo_sec = struct.unpack_from('<H', bpb, 48)[0]
                bk_boot = struct.unpack_from('<H', bpb, 50)[0]
                if bps != 512 or spc == 0 or fat_sz == 0:
                    return
                count_clusters = (tot_sec - (rsvd + num_fats * fat_sz)) // spc
                fh.seek(part_off + rsvd * bps)
                fat_bytes = fh.read(fat_sz * bps)
                total_entries = min(count_clusters + 2, len(fat_bytes) // 4)
                words = memoryview(fat_bytes).cast('I')
                free_cnt = 0
                nxt_free = 0xFFFFFFFF
                for clus in range(2, total_entries):
                    if (words[clus] & 0x0FFFFFFF) == 0:
                        free_cnt += 1
                        if nxt_free == 0xFFFFFFFF:
                            nxt_free = clus
                for sec in (fsinfo_sec, bk_boot + fsinfo_sec if bk_boot else 0):
                    if sec == 0:
                        continue
                    off = part_off + sec * bps
                    fh.seek(off)
                    fsi = bytearray(fh.read(512))
                    if (
                        len(fsi) == 512
                        and struct.unpack_from('<I', fsi, 0)[0] == 0x41615252
                        and struct.unpack_from('<I', fsi, 484)[0] == 0x61417272
                    ):
                        struct.pack_into('<I', fsi, 488, free_cnt)
                        struct.pack_into('<I', fsi, 492, nxt_free)
                        fh.seek(off)
                        fh.write(fsi)
                self.logger.log(
                    '  Updated FAT32 FSInfo: %d free clusters (%.1f MiB)'
                    % (free_cnt, free_cnt * spc * bps / (1024.0 * 1024.0))
                )
        except Exception as exc:
            self.logger.log(
                '  <WARNING> FAT32 FSInfo update skipped: %s' % exc,
                self.logger.WARNING,
            )

    def _stripFreedosBootOverrides(self, dosforgeBin, vhdPath):
        """Remove FreeDOS FDCONFIG/FDAUTO so Top300 CONFIG/AUTOEXEC control boot."""
        for name in sorted(_FREEDOS_BOOT_OVERRIDE_FILES):
            cmd = [dosforgeBin, 'rm', vhdPath, '::/%s' % name]
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=60
                )
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                self.logger.log(
                    '  <WARNING> could not remove %s from VHD: %s' % (name, exc),
                    self.logger.WARNING,
                )
                continue
            if result.returncode == 0:
                self.logger.log('  Removed FreeDOS override %s from VHD' % name)
            else:
                # Missing is fine (already gone / not FreeDOS profile).
                msg = (result.stderr or result.stdout or '').strip()
                if msg and 'not found' not in msg.lower() and 'No such' not in msg:
                    self.logger.log(
                        '  <WARNING> dosforge rm %s: %s' % (name, msg),
                        self.logger.WARNING,
                    )
