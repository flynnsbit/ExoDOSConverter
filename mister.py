import os
import re
import shlex
import util
import shutil
import ntpath
import platform
import misterbatrules
import misteroverrides
from PIL import ImageFont
from PIL import Image
from PIL import ImageDraw


# Removed unused CDs (paths come from data/mister/overrides.csv)
def removeUnusedCds(game, localGameDataOutputDir, logger, scriptDir=None):
    if scriptDir is None:
        # Best-effort: walk up from this module to the converter root.
        scriptDir = os.path.dirname(os.path.abspath(__file__))
    paths = misteroverrides.unused_cd_paths(scriptDir, game, logger=logger)
    if not paths:
        return
    for rel in paths:
        cue = os.path.join(localGameDataOutputDir, util.localOSPath(rel))
        cueDir = os.path.dirname(cue)
        # The unused_cd map carries v5-era relative paths (e.g. "..\\WC\\cd") that
        # may not exist in the eXoDOS v6 extracted layout. Skip gracefully rather
        # than crashing the whole game conversion on a missing cleanup target.
        if not os.path.isdir(cueDir):
            logger.log("      no unused-cd cleanup dir for %s (%s); skipping"
                       % (game, cueDir), logger.WARNING)
            continue
        cdFiles = [file for file in os.listdir(cueDir) if
                   os.path.splitext(ntpath.basename(cue))[0] == os.path.splitext(file)[0]
                   and os.path.splitext(file)[-1].lower() in ['.ccd', '.sub', '.cue', '.iso', '.img', '.bin']]
        for cdFile in cdFiles:
            logger.log("      remove unused cd file %s" % cdFile)
            os.remove(os.path.join(cueDir, cdFile))


def ensure_cwd_is_game_payload(gGator):
    """If <dosname> still exists under the game folder, inject ``cd <dosname>``.

    Safety net when zip flatten did not run. eXoDOS mounts C: at the dosname
    folder; MyMenu starts with CWD at the LFN parent, so relative EXE lines in
    1_Start.bat miss the payload without this cd.

    Guards against false positives when flatten ALREADY succeeded and the game
    merely contains an inner subfolder sharing the same name as ``dosname``
    (e.g. MK2/MK2, Darkseed/DARKSEED, SQ4/SQ4, LSL6CD/LSL6CD, QG4CD/QG4CD,
    StarCon2/starcon2, Wolf3D/WOLF3D):
      1. If 1_Start.bat already ``cd``s into ``<dosname>`` or a subpath under
         it (e.g. ``cd .\\Wolf3D\\wolf3d``), do not inject another ``cd``.
      2. If 1_Start.bat's first relative ``cd`` target or executable/batch
         target (e.g. ``call run`` -> ``run.bat``) already exists in
         ``game_root``, the payload is already at ``game_root`` — do not inject.
    """
    game_root = gGator.getLocalGameOutputDir()
    dosname = gGator.game
    nested = os.path.join(game_root, dosname)
    if not os.path.isdir(nested):
        return
    start_path = os.path.join(game_root, '1_Start.bat')
    if not os.path.isfile(start_path):
        return
    with open(start_path, 'r', encoding='utf-8', errors='replace') as fh:
        lines = fh.readlines()

    dos_l = dosname.lower()
    root_entries = set()
    root_files = set()
    try:
        for entry in os.listdir(game_root):
            el = entry.lower()
            root_entries.add(el)
            if os.path.isfile(os.path.join(game_root, entry)):
                root_files.add(el)
    except OSError:
        pass

    # Helper to test if a relative path exists inside game_root (case-insensitive)
    def _rel_dir_exists_in_root(rel_path):
        cur = game_root
        for part in [p for p in rel_path.replace('\\', '/').split('/') if p and p != '.']:
            if not os.path.isdir(cur):
                return False
            matched = None
            try:
                for entry in os.listdir(cur):
                    if entry.lower() == part.lower() and os.path.isdir(os.path.join(cur, entry)):
                        matched = os.path.join(cur, entry)
                        break
            except OSError:
                return False
            if matched is None:
                return False
            cur = matched
        return True

    # 1) Already has a cd into dosname or a subpath under dosname (e.g. .\Wolf3D\wolf3d)
    #    OR has a relative cd target that already resolves from game_root.
    # 2) Launches a batch/exe (e.g. call run -> run.bat) that already sits in game_root.
    skip_prefixes = (
        'imgset', 'call imgtry', 'imgmount', 'mount ', 'subst ', 'if exist ', 'ver ',
        'set ', 'path', 'cls', '@jchoice', 'jchoice', 'pause', 'rem ',
        'echo', 'mt32-pi', 'd:', 'c:', 'a:',
    )
    for line in lines:
        stripped = line.lstrip('@ \t').rstrip('\r\n').strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith('cd ') or low.startswith('cd\\') or low.startswith('cd/'):
            target = stripped[2:].strip().strip('"').strip("'")
            norm = target.replace('\\', '/').lstrip('./').rstrip('/')
            norm_l = norm.lower()
            if norm_l == dos_l or norm_l.startswith(dos_l + '/'):
                return
            if norm and not target.startswith(('\\', '/')) and _rel_dir_exists_in_root(norm):
                return
            continue
        if any(low == p.strip() or low.startswith(p) for p in skip_prefixes):
            continue
        # Check whether the first invoked batch/executable already exists in game_root.
        cmd_body = stripped[5:].strip() if low.startswith('call ') else stripped
        token = cmd_body.split()[0].strip('"').strip("'") if cmd_body else ''
        if token:
            tok_norm = token.replace('\\', '/')
            if tok_norm.startswith('./'):
                tok_norm = tok_norm[2:]
            tok_l = tok_norm.lower()
            if '/' not in tok_l:
                candidates = (
                    (tok_l,)
                    if '.' in tok_l
                    else (tok_l + '.bat', tok_l + '.exe', tok_l + '.com')
                )
                if any(c in root_files for c in candidates):
                    return
            else:
                parent_rel = os.path.dirname(tok_norm)
                if parent_rel and _rel_dir_exists_in_root(parent_rel):
                    return
        break

    # Insert after leading media / imgset lines so mounts stay at pack paths,
    # then enter the game payload for relative EXEs and nested cds.
    insert_at = 0
    for i, line in enumerate(lines):
        s = line.lstrip('@ \t').lower()
        if (
            s.startswith('imgset')
            or s.startswith('call imgtry')
            or s.startswith('imgmount')
            or s.startswith('mount ')
            or s.startswith('subst ')
            or s.startswith('if exist ')
            or s.startswith('@jchoice')
            or s.startswith('jchoice')
            or s.strip() == ''
            or s.startswith('rem ')
            or s.startswith('echo ')
        ):
            insert_at = i + 1
            continue
        break
    cd_line = 'cd %s\r\n' % dosname
    lines.insert(insert_at, cd_line)
    with open(start_path, 'w', encoding='utf-8', newline='') as fh:
        fh.writelines(lines)
    gGator.logger.log(
        '      inject "cd %s" into 1_Start.bat (nested payload still present)' % dosname
    )


# Creates launch.bat and handles mount and imgmount paths
def batsAndMounts(gGator):
    dosboxBat = open(os.path.join(gGator.getLocalGameOutputDir(), "dosbox.bat"), 'r')
    launchBat = open(os.path.join(gGator.getLocalGameOutputDir(), "1_Start.bat"), 'w', newline='\r\n')
    lines = dosboxBat.readlines()
    for line in lines:
        line = line.lstrip('@ ').rstrip(' \n\r')
        if line.lower() != 'c:' and not line.lower().startswith('path=') and not line.lower().startswith('path ='):
            if line.lower().startswith("imgmount"):
                # DOSBox unmount (`imgmount -u d`) has no native DOS equivalent; skip
                # so it never emits a dummy or duplicate imgset/imgtry line.
                if re.match(r'^imgmount\s+-u\b', line, re.IGNORECASE):
                    continue
                launchBat.write(convertImgMount(line, gGator))
            elif line.startswith("mount") and not line.lower().startswith('mountain'):
                launchBat.write(convertMount(line, gGator))
            elif line.startswith("boot") and line != 'boots':
                if line == 'boot -l c':
                    launchBat.write('imgset r\n')
                elif line != 'boot' and line != 'boot -l a':
                    launchBat.write(convertBoot(line, gGator))
                else:
                    gGator.logger.log('      <ERROR> Impossible to convert "%s" command' % line, gGator.logger.ERROR)
                    launchBat.write(line + '\n')
            elif line.lower() in ['d:', 'f:', 'g:', 'h:', 'i:', 'j:', 'k:']:
                # Single-VHD packs mount CD-ROM as D: via SHSUCDX /L:D.
                launchBat.write('d:\n')
            elif line.lower() == 'slowread' or line.lower().startswith('slowread '):
                # DOSBox-only disk speed limiter utility; not present in native DOS.
                launchBat.write('REM ' + line + '\n')
            elif line.lower().startswith('mixer '):
                # DOSBox-only audio mixer command (e.g. `mixer cdaudio 30`); not present in native DOS.
                launchBat.write('REM ' + line + '\n')
            elif line.lower().startswith('config '):
                launchBat.write(convertSoundConfig(line) + '\n')
            elif line.lower() == 'call run' or line.lower() == 'call run.bat':
                # Always sanitize run.bat for MiSTer native DOS (sound menu
                # choice/CONFIG -set/imgmount commands), not just override-listed titles.
                handleRunBat(gGator)
                # Always terminate the line — missing CRLF here produced the
                # classic "call runcall run" / "call run.batcall run.bat" bug.
                launchBat.write(line + '\n')
            else:
                launchBat.write(line + '\n')
    # Change imgmount iso command to imgset ide10 cdgames/gamefolder/game.iso
    # Include imgset in the outputDir ?
    # Convert imgmount or mount of floppy to imgset fdd0 /floppy/filename.img
    launchBat.close()
    dosboxBat.close()
    createSetupBat(gGator)
    createEditBat(gGator)
    os.remove(os.path.join(gGator.getLocalGameOutputDir(), 'dosbox.bat'))

    # If flatten failed and payload still lives under <dosname>/, ensure 1_Start
    # cds into it (MyMenu CWD is the LFN folder, not the dosname subfolder).
    ensure_cwd_is_game_payload(gGator)

    # Always sanitize every run.bat (root AND nested payload subdirs like T7G/, DESCENT/,
    # KQ6CD/, DOTT/, SKY/, etc.) even when 1_Start.bat calls `run` inside a subdir.
    handleRunBat(gGator)

    # Rewrite DOSBox-era hardcoded `C:\<dosname>` paths in .bat/.ini/.cfg to relative `.`
    # (MiSTer packs place games under C:\GAMES\<Title (Year)>\, never C:\<dosname>\).
    rewriteHardcodedGameRootPaths(gGator)

    # Phase D5 rules engine: rewrite imgset for pack target (R1),
    # pause -> @jchoice (R2), drop dummy directory-unmount lines.
    # target: mister (imgtry) | picogus/picoide (PGUSCD) | picomem (PMCD stub)
    conf = getattr(gGator, 'conversionConf', None) or {}
    pack_target = str(conf.get('misterTarget', 'mister') or 'mister').strip().lower()
    bat_targets = []
    for bat_name in ('1_Start.bat', '3_Setup.bat'):
        p = os.path.join(gGator.getLocalGameOutputDir(), bat_name)
        if os.path.isfile(p):
            bat_targets.append((bat_name, p))
    for rp in _findAllRunBats(gGator):
        bat_targets.append((os.path.relpath(rp, gGator.getLocalGameOutputDir()), rp))
    for bat_label, bat_path in bat_targets:
        n_in, n_out, n_dropped = misterbatrules.apply_rules_to_file(
            bat_path, target=pack_target
        )
        if n_dropped > 0:
            gGator.logger.log(
                "      rules: dropped %i dummy imgset lines from %s"
                % (n_dropped, bat_label))


_SYSTEM_DOS_ROOTS = frozenset({
    'dos', 'drivers', 'ultrasnd', 'games', 'mymenu', 'tmp', 'temp',
    'qemm', 'picomem', 'utils', 'windows', 'win', 'cd', 'floppy',
    'sound', 'sb16', 'mt32', 'sc55', 'gus', 'adlib',
})


def _findAllRunBats(gGator, max_depth=2):
    """Find every run.bat under the game output dir (case-insensitive) up to max_depth."""
    found = []
    seen = set()
    roots = []
    for getter in (gGator.getLocalGameOutputDir, gGator.getLocalGameDataOutputDir):
        try:
            d = getter()
        except Exception:
            d = None
        if d and os.path.isdir(d):
            rp = os.path.realpath(d)
            if rp not in roots:
                roots.append(rp)
    for base in roots:
        for cur, dirs, files in os.walk(base):
            rel = os.path.relpath(cur, base)
            depth = 0 if rel == '.' else rel.count(os.sep) + 1
            if depth >= max_depth:
                dirs[:] = []
            # Skip ULTRASND / CD image folders
            dirs[:] = [d for d in dirs if d.lower() not in ('ultrasnd', 'cd')]
            for fn in files:
                if fn.lower() == 'run.bat':
                    full = os.path.join(cur, fn)
                    rf = os.path.realpath(full)
                    if rf not in seen:
                        seen.add(rf)
                        found.append(full)
    return found


def rewriteHardcodedGameRootPaths(gGator):
    """Rewrite DOSBox-assumed hardcoded C:\\<game_dir> paths in .bat/.cfg/.ini to relative `.`,
    sanitize DOSBox-only directives (LOADFIX, VER set, ASPECT, unguarded SUBST), and
    normalize Build Engine 1024x768 VESA LFB configs for real 486/AO486 hardware.
    """
    game_out = gGator.getLocalGameOutputDir()
    if not os.path.isdir(game_out):
        return

    # Collect candidate DOSBox root folder names belonging to this game:
    # the game's dosName plus depth-1 and depth-2 subdirectories under game_out
    # (e.g. T7G, KQ6CD, GK2DOS, SKY, DOTT.CD inside DOTT/).
    candidates = set()
    game_obj = getattr(gGator, 'game', None)
    dosname = getattr(game_obj, 'dosName', '') or (game_obj if isinstance(game_obj, str) else '')
    if dosname and dosname.lower() not in _SYSTEM_DOS_ROOTS:
        candidates.add(dosname)
    for cur, dirs, _files in os.walk(game_out):
        rel = os.path.relpath(cur, game_out)
        depth = 0 if rel == '.' else rel.count(os.sep) + 1
        dirs[:] = [d for d in dirs if d.lower() not in _SYSTEM_DOS_ROOTS]
        for d in dirs:
            candidates.add(d)
        if depth >= 1:
            dirs[:] = []
    if not candidates:
        return

    # Longest names first so e.g. QG4CDe matches before QG4CD
    ordered = sorted(candidates, key=len, reverse=True)

    def _compile_dir_pats(dir_path):
        """Split candidate names into child subdirs of dir_path (keep) vs flattened/self (strip)."""
        try:
            subdirs = {
                e.lower() for e in os.listdir(dir_path)
                if os.path.isdir(os.path.join(dir_path, e))
            }
        except OSError:
            subdirs = set()
        keep = [c for c in ordered if c.lower() in subdirs]
        strip = [c for c in ordered if c.lower() not in subdirs]
        p_keep_slash = re.compile(
            r'(?<![A-Za-z0-9_])C:\\(' + '|'.join(re.escape(c) for c in keep) + r')\\',
            re.IGNORECASE,
        ) if keep else None
        p_keep_bare = re.compile(
            r'(?<![A-Za-z0-9_])C:\\(' + '|'.join(re.escape(c) for c in keep) + r')(?=$|[\s;,)"\'>])',
            re.IGNORECASE,
        ) if keep else None
        p_strip_slash = re.compile(
            r'(?<![A-Za-z0-9_])C:\\(?:' + '|'.join(re.escape(c) for c in strip) + r')\\',
            re.IGNORECASE,
        ) if strip else None
        p_strip_bare = re.compile(
            r'(?<![A-Za-z0-9_])C:\\(?:' + '|'.join(re.escape(c) for c in strip) + r')(?=$|[\s;,)"\'>])',
            re.IGNORECASE,
        ) if strip else None
        p_abs_cd_keep = re.compile(
            r'^(\s*(?:@\s*)?cd\s+)\\(' + '|'.join(re.escape(c) for c in keep) + r')(?:\\(.*?))?(\s*)$',
            re.IGNORECASE,
        ) if keep else None
        p_abs_cd_strip = re.compile(
            r'^(\s*(?:@\s*)?cd\s+)\\(' + '|'.join(re.escape(c) for c in strip) + r')(?:\\(.*?))?(\s*)$',
            re.IGNORECASE,
        ) if strip else None
        return subdirs, p_keep_slash, p_keep_bare, p_strip_slash, p_strip_bare, p_abs_cd_keep, p_abs_cd_strip

    pat_root_dir = re.compile(
        r'(\bdirectory\s*=\s*)\\(?:' + '|'.join(re.escape(c) for c in ordered) + r')(?=$|[\s;,)"\'>])',
        re.IGNORECASE,
    )
    copy_dot_slash_re = re.compile(r'^(\s*(?:@\s*)?copy\s+.+\s+)\.\\(\s*)$', re.IGNORECASE)
    copy_dir_slash_re = re.compile(r'^(\s*(?:@\s*)?copy\s+.+\s+[A-Za-z0-9_:\\.\-]+)\\(\s*)$', re.IGNORECASE)
    dos4gvm_re = re.compile(r'^(\s*(?:@\s*)?)(set\s+dos4gvm\s*=\s*\S+.*)$', re.IGNORECASE)
    cd_line_re = re.compile(r'^(\s*(?:@\s*)?cd\s+)([A-Za-z0-9_.\-\\]+)(\s*)$', re.IGNORECASE)
    loadfix_re = re.compile(r'^(\s*(?:@\s*)?)loadfix(?:\s+-\d+)?(?:\s+(.*))?$', re.IGNORECASE)
    dosbox_only_re = re.compile(r'^(\s*(?:@\s*)?)((?:ver\s+set|aspect)\b.*)$', re.IGNORECASE)
    subst_re = re.compile(r'^(\s*(?:@\s*)?)(subst\s+.+)$', re.IGNORECASE)
    copy_rel_re = re.compile(r'^(\s*(?:@\s*)?)(copy\s+\.\\([A-Za-z0-9_.\-]+)\\.+)$', re.IGNORECASE)
    rel_self_re_cache = {}

    rewritten_count = 0
    for cur, dirs, files in os.walk(game_out):
        dirs[:] = [d for d in dirs if d.lower() not in ('ultrasnd', 'cd', 'windows')]
        base_pats = _compile_dir_pats(cur)
        for fn in files:
            low = fn.lower()
            is_bat = low.endswith('.bat')
            is_cfg_ini = low.endswith(('.cfg', '.ini', '.cnf', '.rdf')) and low != 'dosbox.cfg'
            is_install_dat = low == 'install.dat'
            if not (is_bat or is_cfg_ini or is_install_dat):
                continue
            full = os.path.join(cur, fn)
            try:
                sz = os.path.getsize(full)
                if sz == 0 or sz > 65536:
                    continue
                raw = open(full, 'rb').read()
            except OSError:
                continue
            # Skip binary .cfg/.dat files (e.g. Miles SOUND.CFG)
            if b'\x00' in raw[:512]:
                continue
            text = raw.decode('latin-1')

            if is_bat:
                # In .bat files:
                # 1) Distinguish child subdirs (keep: C:\ACCLAIM\ -> .\ACCLAIM\) from
                #    flattened/self dirs (strip: C:\T7G\ -> .\), tracking `cd <subdir>` dynamically.
                # 2) On another drive (e.g. after `D:`), use `C:.\` / `C:.`.
                # 3) Fix `copy <src> .\` -> `copy <src> .` (MS-DOS 7.1 rejects trailing `\`).
                # 4) Strip DOSBox-only `loadfix`, comment `ver set`/`aspect`, guard `subst`.
                # 5) Guard `cd <dir>` / `copy .\<dir>\...` when `<dir>` does not exist in cur dir.
                out_lines = []
                file_switches_drive = bool(
                    re.search(r'(?:^|\s)[d-z]:(?:\s|$)', text, re.IGNORECASE | re.MULTILINE)
                )
                on_other_drive = False
                changed = False
                cur_bat_dir = cur
                cur_pats = base_pats
                cur_base_low = os.path.basename(cur_bat_dir).lower()

                # Special check: Discworld (1995) 1_Start.bat calls `run` when `run.bat` is
                # missing from eXoDOS dw1.zip and the game lives in DISCWLD.CD\DISC.BAT.
                discwld_bat = os.path.join(game_out, 'DISCWLD.CD', 'DISC.BAT')
                missing_root_run = (
                    low == '1_start.bat'
                    and os.path.realpath(cur) == os.path.realpath(game_out)
                    and not os.path.isfile(os.path.join(game_out, 'run.bat'))
                    and os.path.isfile(discwld_bat)
                )
                has_goldtet_cmd = (
                    low == '1_start.bat'
                    and 'tetdos' in text.lower()
                    and 'goldtet' not in text.lower()
                )
                goldtet_injected = False

                for ln in text.splitlines(keepends=True):
                    eol = '\r\n' if ln.endswith('\r\n') else ('\n' if ln.endswith('\n') else '')
                    core = ln[:-len(eol)] if eol else ln
                    s = core.strip().lower()

                    if has_goldtet_cmd and not goldtet_injected and (s == 'd:' or s.startswith('tetdos')):
                        out_lines.append('if not exist C:\\GOLDTET\\NUL md C:\\GOLDTET' + (eol or '\r\n'))
                        goldtet_injected = True
                        changed = True

                    if re.match(r'^[d-z]:$', s) or re.search(r'\s[d-z]:$', s):
                        on_other_drive = True
                    elif s == 'c:':
                        on_other_drive = False
                    elif s.startswith(':'):
                        # Only reset tracked bat dir on top-level menu/audio branch labels,
                        # NOT inline flow labels like `:vesafound` after `cd .\BIRTHRT`.
                        lbl = s.lstrip(':').strip()
                        if lbl in (
                            'menu', 'menu1', 'menu2', 'start', 'sb', 'sb16', 'sbpro',
                            'adlib', 'mt32', 'sc55', 'gus', 'gm', 'quit', 'exit', 'end',
                            'network', 'cd', 'floppy', 'fsb16', 'fmt32', 'epi1', 'epi2', 'epi3',
                        ):
                            cur_bat_dir = cur
                            cur_pats = base_pats
                            cur_base_low = os.path.basename(cur_bat_dir).lower()

                    new_core = core

                    # Fix Discworld (1995) missing root run.bat
                    if missing_root_run and s in ('call run', 'call run.bat', 'run', 'run.bat'):
                        out_lines.append('cd DISCWLD.CD\r\n')
                        out_lines.append('call DISC.BAT\r\n')
                        changed = True
                        continue

                    # Fix Tandy-mode SCUMM launchers (Maniac Mansion Enhanced / Zak McKracken Enhanced)
                    # on VGA/AO486 hardware: switch `maniac p` / `zak prefs` -> EGA (`e`) mode.
                    if low == '1_start.bat':
                        if re.match(r'^maniac\s+p\s*$', s):
                            new_core = 'maniac e'
                        elif re.match(r'^zak\s+prefs\s*$', s):
                            new_core = 'zak e'

                    # Epic Pinball CD (`D:\PINBALL\PINBALL`) checks hardcoded `C:\EPIC\PINCD`;
                    # stage the preconfigured `EPIC\*.*` files there before switching to `D:`.
                    if (
                        low == 'run.bat'
                        and s == 'd:'
                        and cur_base_low == 'epic'
                        and os.path.isfile(os.path.join(cur_bat_dir, 'SOUNDCRD.INF'))
                        and 'c:\\epic\\pincd' not in text.lower()
                    ):
                        out_lines.append('if not exist C:\\EPIC\\NUL md C:\\EPIC\r\n')
                        out_lines.append('if not exist C:\\EPIC\\PINCD\\NUL md C:\\EPIC\\PINCD\r\n')
                        out_lines.append('copy *.* C:\\EPIC\\PINCD >NUL\r\n')
                        changed = True

                    # Earthworm Jim 2 CD (`D:\EWJ2`) checks hardcoded `C:\EWJ\SOUND.CFG`;
                    # stage `.\EWJ\SOUND.CFG` there before switching to `D:`.
                    if (
                        low == 'run.bat'
                        and s == 'd:'
                        and 'ewj2' in text.lower()
                        and os.path.isfile(os.path.join(cur_bat_dir, 'EWJ', 'SOUND.CFG'))
                        and 'c:\\ewj' not in text.lower()
                    ):
                        out_lines.append('if not exist C:\\EWJ\\NUL md C:\\EWJ\r\n')
                        out_lines.append('copy .\\EWJ\\SOUND.CFG C:\\EWJ >NUL\r\n')
                        changed = True

                    # Shadow of the Comet CD (`D:\SHADOW`) checks hardcoded `C:\INFOGRAM\SHADOW.CD\SHADO_CD.CFG`.
                    if (
                        low == 'run.bat'
                        and s == 'd:'
                        and 'shadow' in text.lower()
                        and os.path.isfile(os.path.join(cur_bat_dir, 'INFOGRAM', 'SHADOW.CD', 'SHADO_CD.CFG'))
                        and 'c:\\infogram' not in text.lower()
                    ):
                        out_lines.append('if not exist C:\\INFOGRAM\\NUL md C:\\INFOGRAM\r\n')
                        out_lines.append('if not exist C:\\INFOGRAM\\SHADOW.CD\\NUL md C:\\INFOGRAM\\SHADOW.CD\r\n')
                        out_lines.append('copy .\\INFOGRAM\\SHADOW.CD\\*.* C:\\INFOGRAM\\SHADOW.CD >NUL\r\n')
                        changed = True

                    # Genocide 2 (`G2\GAME.BAT`): Borland 32RTM swapfile (`makeswap` / `DPMI32=SWAPFILE`)
                    # fails on MS-DOS 7.1 FAT32 with >=16MB RAM; skip swapfile cleanly.
                    if low == 'game.bat' and (
                        'makeswap' in s or s.startswith('set dpmi32=') or 'edpmi.swp' in s
                    ):
                        new_core = 'REM ' + new_core

                    # Wonderland (`run.bat`): `-disp p` is Plantronics/PCjr; use VGA `-disp v` on AO486/VGA.
                    if low == 'run.bat' and re.match(r'^game\s+-disp\s+p\b', s):
                        new_core = re.sub(r'(?i)(-disp\s+)p\b', r'\g<1>v', new_core)

                    # Strip DOSBox `loadfix [-NNN]`
                    m_lf = loadfix_re.match(new_core)
                    if m_lf:
                        rest = (m_lf.group(2) or '').strip()
                        new_core = (m_lf.group(1) + rest) if rest else (m_lf.group(1) + 'REM ' + new_core.strip())

                    # Comment DOSBox-only `VER set ...` and `ASPECT ...`
                    m_dbx = dosbox_only_re.match(new_core)
                    if m_dbx:
                        new_core = m_dbx.group(1) + 'REM ' + m_dbx.group(2)

                    # Guard `subst` when C:\DOS\SUBST.EXE is not installed
                    m_sub = subst_re.match(new_core)
                    if m_sub:
                        new_core = m_sub.group(1) + 'if exist C:\\DOS\\SUBST.EXE ' + m_sub.group(2)

                    subdirs, p_keep_slash, p_keep_bare, p_strip_slash, p_strip_bare, p_abs_cd_keep, p_abs_cd_strip = cur_pats

                    # Rewrite C:\<subdir> paths (preserve child subdirs, strip flattened/self)
                    if 'c:\\' in new_core.lower():
                        pfx = 'C:.' if (on_other_drive or file_switches_drive) else '.'
                        if p_keep_slash:
                            new_core = p_keep_slash.sub(pfx + r'\\\1\\', new_core)
                        if p_keep_bare:
                            new_core = p_keep_bare.sub(pfx + r'\\\1', new_core)
                        if p_strip_slash:
                            new_core = p_strip_slash.sub(pfx + '\\\\', new_core)
                        if p_strip_bare:
                            new_core = p_strip_bare.sub(pfx, new_core)

                    # If we already `cd`'d into a subdir, strip redundant `.\<cur_base>\` prefix
                    # (e.g. Lighthouse light.bat: `cd lightdos` then `.\lightdos\sier` -> `.\sier`)
                    if cur_bat_dir != cur and cur_base_low and ('.\\' + cur_base_low + '\\') in new_core.lower():
                        pat_self = rel_self_re_cache.get(cur_base_low)
                        if pat_self is None:
                            pat_self = re.compile(r'(?<![A-Za-z0-9_])\.\\' + re.escape(cur_base_low) + r'\\', re.IGNORECASE)
                            rel_self_re_cache[cur_base_low] = pat_self
                        new_core = pat_self.sub('.\\\\', new_core)

                    if 'directory' in new_core.lower():
                        new_core = pat_root_dir.sub(r'\1.', new_core)

                    m_cp = copy_dot_slash_re.match(new_core)
                    if m_cp:
                        new_core = m_cp.group(1) + '.' + m_cp.group(2)
                    else:
                        m_cpdir = copy_dir_slash_re.match(new_core)
                        if m_cpdir and not m_cpdir.group(1).rstrip().endswith(':'):
                            new_core = m_cpdir.group(1) + m_cpdir.group(2)

                    # Guard `copy .\<missing_dir>\...` (e.g. Ishar 2 save import from .\ishar1\)
                    m_cprel = copy_rel_re.match(new_core)
                    if m_cprel and m_cprel.group(3).lower() not in subdirs:
                        new_core = m_cprel.group(1) + 'if exist .\\' + m_cprel.group(3) + '\\NUL ' + m_cprel.group(2)

                    # Disable DOS/4GW virtual memory swapfile (breaks on MS-DOS 7.1 FAT32 with >=16MB RAM)
                    m_vm = dos4gvm_re.match(new_core)
                    if m_vm:
                        new_core = m_vm.group(1) + 'REM ' + m_vm.group(2)

                    # Rewrite absolute DOSBox root `CD \<subdir>` / `CD \<subdir>\<rest>`
                    if not on_other_drive:
                        if p_abs_cd_keep:
                            m_acdk = p_abs_cd_keep.match(new_core)
                            if m_acdk:
                                rest = (m_acdk.group(3) or '').strip()
                                new_core = m_acdk.group(1) + '.\\' + m_acdk.group(2) + (('\\' + rest) if rest else '')
                        if p_abs_cd_strip:
                            m_acds = p_abs_cd_strip.match(new_core)
                            if m_acds:
                                target_name = m_acds.group(2).lower()
                                rest = (m_acds.group(3) or '').strip()
                                if target_name in (cur_base_low, dosname.lower()):
                                    if rest:
                                        new_core = m_acds.group(1) + rest
                                    else:
                                        new_core = 'REM ' + new_core

                    # Track relative `cd <subd>` and guard nonexistent `cd <dir>` (e.g. Harvester/Ishar2/LOLCD)
                    if not on_other_drive:
                        m_cd = cd_line_re.match(new_core)
                        if m_cd:
                            cd_arg = m_cd.group(2).strip().rstrip('\\')
                            if cd_arg == '..':
                                parent = os.path.dirname(cur_bat_dir)
                                if os.path.realpath(parent).startswith(os.path.realpath(game_out)):
                                    cur_bat_dir = parent
                                    cur_pats = _compile_dir_pats(cur_bat_dir)
                                    cur_base_low = os.path.basename(cur_bat_dir).lower()
                            elif cd_arg not in ('.', '\\'):
                                clean_rel = cd_arg[2:] if cd_arg.startswith('.\\') else cd_arg
                                next_dir = os.path.normpath(os.path.join(cur_bat_dir, clean_rel.replace('\\', os.sep)))
                                # Case-insensitive resolve on POSIX filesystems
                                if not os.path.isdir(next_dir):
                                    probe = cur_bat_dir
                                    ok = True
                                    for part in clean_rel.split('\\'):
                                        if not part or part == '.':
                                            continue
                                        found_part = None
                                        try:
                                            for ent in os.listdir(probe):
                                                if ent.lower() == part.lower() and os.path.isdir(os.path.join(probe, ent)):
                                                    found_part = ent
                                                    break
                                        except OSError:
                                            pass
                                        if found_part is None:
                                            ok = False
                                            break
                                        probe = os.path.join(probe, found_part)
                                    if ok:
                                        next_dir = probe
                                if os.path.isdir(next_dir):
                                    cur_bat_dir = next_dir
                                    cur_pats = _compile_dir_pats(cur_bat_dir)
                                    cur_base_low = os.path.basename(cur_bat_dir).lower()
                                elif not cd_arg.startswith('\\') and '\\' not in clean_rel and len(clean_rel) > 8 and clean_rel[:8].lower() in subdirs:
                                    # DOSBox 8.3 truncation compatibility (e.g. Gobliins 2 `CD GOBLIINS2` -> `CD GOBLIINS`)
                                    short8 = clean_rel[:8]
                                    new_core = m_cd.group(1) + short8 + m_cd.group(3)
                                    next8 = os.path.join(cur_bat_dir, short8)
                                    if not os.path.isdir(next8):
                                        for ent in os.listdir(cur_bat_dir):
                                            if ent.lower() == short8.lower() and os.path.isdir(os.path.join(cur_bat_dir, ent)):
                                                next8 = os.path.join(cur_bat_dir, ent)
                                                break
                                    if os.path.isdir(next8):
                                        cur_bat_dir = next8
                                        cur_pats = _compile_dir_pats(cur_bat_dir)
                                        cur_base_low = os.path.basename(cur_bat_dir).lower()
                                elif not cd_arg.startswith('\\') and (
                                    clean_rel.lower() == dosname.lower()
                                    or clean_rel.lower() == cur_base_low
                                    or clean_rel.lower() in ('ishar1', 'harvest')
                                ):
                                    new_core = 'if exist %s\\NUL %s%s%s' % (
                                        cd_arg, m_cd.group(1), m_cd.group(2), m_cd.group(3)
                                    )

                    if new_core != core:
                        changed = True
                    # Always emit CRLF in .bat files so MS-DOS 7.1 COMMAND.COM never concatenates LF lines
                    out_eol = '\r\n' if eol else ''
                    if eol == '\n':
                        changed = True
                    out_lines.append(new_core + out_eol)
                new_text = ''.join(out_lines)
            else:
                subdirs, p_keep_slash, p_keep_bare, p_strip_slash, p_strip_bare, _, _ = base_pats
                new_text = text
                if 'c:\\' in new_text.lower():
                    if p_keep_slash:
                        new_text = p_keep_slash.sub(r'.\\\1\\', new_text)
                    if p_keep_bare:
                        new_text = p_keep_bare.sub(r'.\\\1', new_text)
                    if p_strip_slash:
                        new_text = p_strip_slash.sub('.\\\\', new_text)
                    if p_strip_bare:
                        new_text = p_strip_bare.sub('.', new_text)
                if 'directory' in new_text.lower():
                    new_text = pat_root_dir.sub(r'\1.', new_text)
                # MDK.CFG requires trailing backslash on `hddata = .\`
                if low == 'mdk.cfg':
                    new_text = re.sub(r'(?im)^(\s*hddata\s*=\s*)\.(\s*)$', r'\g<1>.\\\2', new_text)
                # Build Engine (Duke3D, Shadow Warrior, Blood): eXoDOS ships VESA 2.0
                # 1024x768 ScreenMode=1 which page-faults DOS/4GW without LFB. Use safe
                # VGA Mode 13h Screen Buffered (ScreenMode=2, 320x200).
                if '[screen setup]' in new_text.lower() and re.search(r'(?im)^\s*ScreenMode\s*=\s*1\b', new_text):
                    m_w = re.search(r'(?im)^\s*ScreenWidth\s*=\s*(\d+)', new_text)
                    if m_w and int(m_w.group(1)) >= 800:
                        new_text = re.sub(r'(?im)^(\s*ScreenMode\s*=\s*)1\b', r'\g<1>2', new_text)
                        new_text = re.sub(r'(?im)^(\s*ScreenWidth\s*=\s*)\d+\b', r'\g<1>320', new_text)
                        new_text = re.sub(r'(?im)^(\s*ScreenHeight\s*=\s*)\d+\b', r'\g<1>200', new_text)
                # Daggerfall Z.CFG: cap texturememory/objmemsize at 12000 so 32MB/64MB 486s never OOM
                if low == 'z.cfg' and 'texturememory' in new_text.lower():
                    new_text = re.sub(
                        r'(?im)^(\s*(?:texturememory|objmemsize)\s+)(\d+)',
                        lambda m: m.group(1) + str(min(int(m.group(2)), 12000)),
                        new_text,
                    )
                # Sierra SCI0 (1988-1990): SNDBLAST.DRV has a hardcoded CPU speed loop that
                # fails `Unable to initialize your music hardware` on >=33MHz 486/AO486 CPUs.
                # Switch to ADL.DRV (AdLib OPL2, works on SB16 at any speed) when present.
                if low.endswith('.cfg') and 'sndblast.drv' in new_text.lower():
                    try:
                        has_adl = any(e.lower() == 'adl.drv' for e in os.listdir(cur))
                    except OSError:
                        has_adl = False
                    if has_adl:
                        new_text = re.sub(
                            r'(?im)^(\s*soundDrv\s*=\s*)SNDBLAST\.DRV\b',
                            r'\g<1>ADL.DRV',
                            new_text,
                        )
                # Genocide 2 (`G2.CNF`): switch ET4000-only mode to universal STANDARD VGA
                if low == 'g2.cnf' and 'screensystem' in new_text.lower():
                    new_text = re.sub(
                        r'(?im)^(\s*ScreenSystem\s*=\s*)ET4000\b',
                        r'\g<1>STANDARD',
                        new_text,
                    )
                # Flight Unlimited (`FLITE.CFG`): replace `-1` digital SB auto-probe with explicit SB16
                if low == 'flite.cfg' and 'digi_port' in new_text.lower():
                    new_text = re.sub(r'(?im)^(\s*digi_port\s+)-1\b', r'\g<1>544', new_text)
                    new_text = re.sub(r'(?im)^(\s*digi_irq\s+)-1\b', r'\g<1>7', new_text)
                    new_text = re.sub(r'(?im)^(\s*digi_dma8\s+)-1\b', r'\g<1>1', new_text)
                    new_text = re.sub(r'(?im)^(\s*digi_dma16\s+)-1\b', r'\g<1>5', new_text)
                # Miles AIL 3.x DIG.INI / MDI.INI: replace -1 autodetect with explicit SB16 IRQ 7 / DMA 1 / DMA16 5
                if low in ('dig.ini', 'mdi.ini') and 'miles design audio' in new_text.lower() and '220h' in new_text.lower():
                    new_text = re.sub(r'(?im)^(IRQ\s+)-1\b', r'\g<1>7', new_text)
                    new_text = re.sub(r'(?im)^(DMA_8_BIT\s+)-1\b', r'\g<1>1', new_text)
                    new_text = re.sub(r'(?im)^(DMA_16_BIT\s+)-1\b', r'\g<1>5', new_text)
                changed = new_text != text

            if changed:
                with open(full, 'wb') as fh:
                    fh.write(new_text.encode('latin-1'))
                rewritten_count += 1
    if rewritten_count > 0:
        gGator.logger.log(
            '      rewrote hardcoded C:\\<dosname> paths in %i config/batch file(s)' % rewritten_count
        )


# Treat run.bat command(s) inside game directory and nested payload subdirs
def handleRunBat(gGator):
    runBats = _findAllRunBats(gGator)
    if not runBats:
        return
    # Add some hardcoded lines which are impossible to handle generically
    handled = {
        'imgmount d ".\\cd\\comma2.iso" ".\\cd\\comma1.iso" ".\\cd\\cover3.cue" -t cdrom': 'imgset ide10 "/cd/comcon/comma2.iso"',
        'imgmount d ".\\cd\\cover3.cue" ".\\cd\\comma2.iso" ".\\cd\\comma1.iso" -t cdrom': 'imgset ide10 "/cd/comcon/cover3.cue"',
        'imgmount d ".\\cd\\redal2.iso" ".\\cd\\redal1.iso" ".\\cd\\redal3.cue" ".\\cd\\redal4.cue" -t cdrom':
            'imgset ide10 "/cd/comconra/redal2.iso"',
        'imgmount d ".\\cd\\redal4.cue" ".\\cd\\redal1.iso" ".\\cd\\redal2.iso" ".\\cd\\redal3.cue" -t cdrom':
            'imgset ide10 "/cd/comconra/redal4.cue"',
        'imgmount d ".\\cd\\redal3.cue" ".\\cd\\redal1.iso" ".\\cd\\redal2.iso" ".\\cd\\redal4.cue" -t cdrom':
            'imgset ide10 "/cd/comconra/redal3.cue"',
        'imgmount d .\\cd\\redal4.cue -t cdrom': 'imgset ide10 "/cd/comconra/redal4.cue"'
    }
    if_prefix_re = re.compile(
        r'^(if\s+(?:not\s+)?(?:exist\s+\S+|\S+\s*==\s*\S+)\s+)(.+)$',
        re.IGNORECASE,
    )
    for runBat in runBats:
        with open(runBat, 'r', encoding='latin-1', errors='replace') as runFile:
            raw_lines = runFile.readlines()
        with open(runBat + '1', 'w', encoding='latin-1', newline='\r\n') as runFileClone:
            for rawline in raw_lines:
                cmdline = rawline.lstrip('@ ').rstrip(' \n\r')
                rewritten = _rewriteRunBatLine(cmdline, handled, if_prefix_re, gGator)
                runFileClone.write(rewritten.rstrip('\r\n') + '\n')
        os.remove(runBat)
        os.rename(runBat + '1', runBat)


def _rewriteRunBatLine(cmdline, handled, if_prefix_re, gGator):
    """Rewrite a single run.bat line (including IF EXIST ... prefixed lines) for MiSTer DOS."""
    prefix = ''
    body = cmdline
    m = if_prefix_re.match(cmdline)
    if m:
        prefix = m.group(1)
        body = m.group(2).strip()

    low = body.lower()
    if low == 'choice' or low.startswith('choice '):
        replacement = ('JCHOICE' if body.startswith('CHOICE') else 'jchoice') + body[len('choice'):]
        return prefix + replacement
    if low.startswith('imgmount '):
        # DOSBox unmount (`imgmount -u d`) has no native DOS equivalent; drop/comment cleanly.
        if re.match(r'^imgmount\s+-u\b', low):
            return 'REM ' + cmdline
        if body not in handled:
            handled[body] = convertImgMount(body, gGator).rstrip('\r\n')
        # If prefixed with IF EXIST ..., inline imgset (misterbatrules upgrades it to CALL imgtry).
        return prefix + handled[body]
    if low.startswith('config '):
        converted = convertSoundConfig(body)
        if converted.startswith('REM '):
            return 'REM ' + cmdline
        return prefix + converted
    # MS-DOS 7.1 COMMAND.COM fails on `copy <src> .\` (trailing backslash on `.`)
    if low.startswith('copy ') and body.rstrip().endswith(' .\\'):
        return prefix + body.rstrip()[:-1]
    return cmdline


# Convert sound command for MiSTeR
def convertSoundConfig(line):
    low = line.lower()
    if 'mididevice' in low:
        if 'mt32' in low:
            return 'mt32-pi -m -v'
        elif 'fluidsynth' in low:
            return 'mt32-pi -g -v'
    return 'REM ' + line


# Convert imgmount command for MiSTeR
def convertImgMount(line, gGator):
    return handlesFileType(line, 2, gGator)


# Convert mount command for MiSTeR
def convertMount(line, gGator):
    return handlesFileType(line, 2, gGator)


# Convert boot command for MiSTeR
def convertBoot(line, gGator):
    return handlesFileType(line, 1, gGator)


# Determine type of files
def handlesFileType(line, pathPos, gGator):
    try:
        params = shlex.split(line, posix=False)
    except ValueError:
        params = line.split(' ')
    if len(params) <= pathPos:
        return 'REM ' + line + '\n'
    path = params[pathPos].strip('"\'')
    if params[0].lower() in ['imgmount', 'mount']:
        if params[-1].rstrip('\n\r ').lower() in ('cdrom', 'iso'):
            localPath = locateMountedFiles(path, gGator)
            misterCommand = convertCD(localPath, gGator, params[1].lower())
            # Multi-disc imgmount: move sibling images too (skip flags like -t/-fs).
            if len(params) > 5 and params[3] != '-t':
                i = 3
                while i < (len(params) - 2):
                    if params[i].startswith('-'):
                        break
                    localPath = locateMountedFiles(params[i].strip('"\''), gGator)
                    # Only move the other CDs
                    convertCD(localPath, gGator, params[1].lower())
                    i = i + 1
            return misterCommand
        elif params[-1].rstrip('\n\r ').lower() == 'floppy':
            localPath = locateMountedFiles(path, gGator)
            misterCommand = convertFloppy(localPath, gGator, params[1].lower())
            # Multi-disk floppy imgmount: move sibling images too (e.g. CKeen6
            # ALIENS_D1/D2/D3). Only the first image gets the imgset line.
            if len(params) > 5 and params[3] != '-t':
                i = 3
                while i < (len(params) - 2):
                    if params[i].startswith('-'):
                        break
                    sibling = locateMountedFiles(params[i].strip('"\''), gGator)
                    convertFloppy(sibling, gGator, params[1].lower(), emit_command=False)
                    i = i + 1
            return misterCommand
        else:  # Treat default version as cd / mounted folder
            localPath = locateMountedFiles(path, gGator)
            drv_letter = params[1].rstrip('\n\r ').lower()
            if drv_letter == 'c':
                return convertBootDisk(localPath, gGator)
            else:
                return convertCD(localPath, gGator, drv_letter)
    else:  # Boot command
        localPath = locateMountedFiles(path, gGator)
        return convertFloppy(localPath, gGator, 'a')


# Locate mounted files
def locateMountedFiles(path, gGator):
    if platform.system() == 'Windows':
        path = path.replace('/', '\\')

    # Normalise leading .\ / ./ so joins don't lose the game root.
    clean = path.replace('/', os.sep).replace('\\', os.sep)
    while clean.startswith('.' + os.sep):
        clean = clean[2:]
    if clean.startswith(os.sep):
        clean = clean.lstrip(os.sep)

    candidates = [
        util.localOSPath(os.path.join(gGator.getLocalGameOutputDir(), clean)),
        util.localOSPath(os.path.join(gGator.getLocalGameDataOutputDir(), clean)),
        util.localOSPath(os.path.join(gGator.outputDir, clean)),
        # Conf rewrite often drops the dosname folder (.\eXoDOS\CKeen6\floppy\X
        # → .\floppy\X). Game data lives under <title>/<dosname>/floppy/X.
        util.localOSPath(os.path.join(gGator.getLocalGameOutputDir(), gGator.game, clean)),
        util.localOSPath(os.path.join(gGator.getLocalGameDataOutputDir(), gGator.game, clean)),
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate

    # Source bats may still carry ".\eXoDOS\<dosname>\..." — strip and retry.
    strippedPath = __stripExoLayoutPrefix__(path)
    if strippedPath is not None:
        for root in (
            gGator.getLocalGameOutputDir(),
            gGator.getLocalGameDataOutputDir(),
        ):
            candidate = util.localOSPath(os.path.join(root, strippedPath))
            if os.path.exists(candidate):
                return candidate
            # Also try without the dosname segment (already under game output).
            parts = [p for p in strippedPath.replace('/', os.sep).split(os.sep) if p]
            if len(parts) >= 2 and parts[0].lower() == str(gGator.game).lower():
                candidate = util.localOSPath(os.path.join(root, *parts[1:]))
                if os.path.exists(candidate):
                    return candidate

    # Basename walk under the game folder (last resort for rewritten paths).
    base = ntpath.basename(path)
    if base:
        for root in (gGator.getLocalGameOutputDir(), gGator.getLocalGameDataOutputDir()):
            if not os.path.isdir(root):
                continue
            for dirpath, _dirs, files in os.walk(root):
                if base in files:
                    return os.path.join(dirpath, base)
                # Case-insensitive basename match (eXo confs sometimes wrong case).
                base_l = base.lower()
                for f in files:
                    if f.lower() == base_l:
                        return os.path.join(dirpath, f)

    # eXo conf typo / rename: e.g. Blood dosbox.conf says BLOOD121.CUE but the
    # zip ships BLOODCD1.cue/.img. If the path points under cd/, pick the only
    # (or best) disc image present so convertCD still moves external media.
    # Note: cleaned paths look like "cd/BLOOD121.CUE" (no leading slash), so
    # match "cd/" prefix / path segment, not only "/cd/".
    clean_l = clean.lower().replace('\\', '/')
    path_parts = [p for p in clean_l.split('/') if p]
    is_cd_path = (
        clean_l == 'cd'
        or clean_l.startswith('cd/')
        or clean_l.endswith('/cd')
        or '/cd/' in clean_l
        or 'cd' in path_parts
    )
    if is_cd_path:
        for root in (gGator.getLocalGameOutputDir(), gGator.getLocalGameDataOutputDir()):
            cd_dir = os.path.join(root, 'cd')
            if not os.path.isdir(cd_dir):
                # Also try <dosname>/cd after incomplete flatten
                cd_dir = os.path.join(root, str(gGator.game), 'cd')
            if not os.path.isdir(cd_dir):
                continue
            disc_ext = {'.cue', '.iso', '.img', '.bin', '.ccd'}
            discs = [
                f for f in os.listdir(cd_dir)
                if os.path.splitext(f)[1].lower() in disc_ext
            ]
            if not discs:
                continue
            # Prefer .cue when present (imgset/imgtry), else first disc image.
            cues = [f for f in discs if f.lower().endswith('.cue')]
            pick = sorted(cues)[0] if cues else sorted(discs)[0]
            found = os.path.join(cd_dir, pick)
            gGator.logger.log(
                '      CD path %s missing; using on-disk %s' % (path, found)
            )
            return found

    # Return the primary candidate even if missing so callers can log it.
    return candidates[0]


# Strips a leading "[.\]eXoDOS\<dosname>\" segment from an eXoDOS source path so
# it matches the flattened game output layout. Returns None if no such prefix.
def __stripExoLayoutPrefix__(path):
    parts = [p for p in path.replace('/', '\\').split('\\') if p not in ('', '.')]
    if len(parts) >= 3 and parts[0].lower() == 'exodos':
        return os.path.join(*parts[2:])
    return None


# Convert cds file
def convertCD(localPath, gGator, letter='d'):
    # Move cds file
    # TODO see if we can do makedirs below instead
    os.makedirs(os.path.join(gGator.outputDir, 'cd'), exist_ok=True)

    if os.path.isdir(localPath):
        return convertMountedFolder(letter, localPath, gGator)
    else:
        gameCDDir = os.path.join(gGator.outputDir, 'cd', gGator.game)
        # Move cds file
        os.makedirs(gameCDDir, exist_ok=True)

        imgmountDir = os.path.dirname(localPath)

        # Robustness guard: some games (notably multi-disc titles whose source
        # bats reference CD images via a path layout the extractor flattens, e.g.
        # eXoDOS v6 comconra/WC2DLX) resolve to a directory that does not exist on
        # disk. Listing it would raise FileNotFoundError and abort the WHOLE game
        # conversion. Warn and emit the imgset line on a best-effort basis instead
        # of crashing; such games are flagged for a per-game override.
        if not os.path.isdir(imgmountDir):
            already_staged = bool(ntpath.basename(localPath)) and os.path.isfile(
                os.path.join(gameCDDir, ntpath.basename(localPath))
            )
            if not already_staged:
                gGator.logger.log(
                    '      <WARNING> CD source dir not found for "%s" (%s); '
                    'emitting imgset line without moving CD files - this game likely '
                    'needs a per-game override' % (gGator.game, imgmountDir),
                    gGator.logger.WARNING)
        else:
            stem_lower = os.path.splitext(ntpath.basename(localPath))[0].lower()
            cue_refs = set()
            compressed_audio_refs = []
            if localPath.lower().endswith('.cue') and os.path.isfile(localPath):
                try:
                    with open(localPath, 'r', encoding='latin-1', errors='replace') as cue_fh:
                        for cue_line in cue_fh:
                            m_file = re.match(r'^\s*FILE\s+"([^"]+)"', cue_line, re.IGNORECASE)
                            if not m_file:
                                m_file = re.match(r'^\s*FILE\s+(\S+)', cue_line, re.IGNORECASE)
                            if m_file:
                                ref_base = ntpath.basename(m_file.group(1)).lower()
                                cue_refs.add(ref_base)
                                if os.path.splitext(ref_base)[1] in ('.ogg', '.mp3', '.flac', '.fla'):
                                    compressed_audio_refs.append(ref_base)
                except OSError:
                    pass
            if compressed_audio_refs:
                gGator.logger.log(
                    '      <WARNING> %s CUE references compressed CD audio (%s); '
                    'MiSTer ao486 IDE CD requires raw BIN/IMG or CHD for CD audio'
                    % (gGator.game, ', '.join(compressed_audio_refs[:3])),
                    gGator.logger.WARNING,
                )

            cdFiles = [
                file for file in os.listdir(imgmountDir)
                if (
                    os.path.splitext(file)[0].lower() == stem_lower
                    and os.path.splitext(file)[-1].lower() in ['.ccd', '.sub', '.cue', '.iso', '.img', '.bin', '.chd']
                ) or file.lower() in cue_refs
            ]
            for cdFile in cdFiles:
                src = os.path.join(imgmountDir, cdFile)
                dst = os.path.join(gameCDDir, cdFile)
                if os.path.isfile(src) and os.path.abspath(src) != os.path.abspath(dst):
                    gGator.logger.log("      move %s to %s folder" % (cdFile, 'cd'))
                    if os.path.exists(dst):
                        os.remove(dst)
                    shutil.move(src, dst)
            # Move remaining WAV/OGG/MP3 music files next to the disc
            musicFiles = [file for file in os.listdir(imgmountDir)
                          if os.path.splitext(file)[-1].lower() in ['.ogg', '.mp3', '.wav']]
            for musicFile in musicFiles:
                src = os.path.join(imgmountDir, musicFile)
                dst = os.path.join(gameCDDir, musicFile)
                if os.path.isfile(src) and os.path.abspath(src) != os.path.abspath(dst):
                    gGator.logger.log("      move %s to %s folder" % (musicFile, 'cd'))
                    if os.path.exists(dst):
                        os.remove(dst)
                    shutil.move(src, dst)
            # Delete all FLAC and FLA files
            flacFiles = [file for file in os.listdir(imgmountDir)
                         if os.path.splitext(file)[-1].lower() in ['.flac', '.fla']]
            for flacFile in flacFiles:
                os.remove(os.path.join(imgmountDir, flacFile))
        # Modify and return command line. Optional mount_other_game_cd override
        # redirects the mount path to another title's disc ONLY when this game
        # did not stage its own disc into /cd/<game>/ (prevents breaking
        # standalone packs where the game ships its own CD, e.g. KQ5, or where
        # the referenced sibling title is not included in the pack).
        own_base = ntpath.basename(localPath)
        own_staged = bool(own_base) and os.path.isfile(os.path.join(gameCDDir, own_base))
        script_dir = getattr(gGator, 'scriptDir', os.path.dirname(os.path.abspath(__file__)))
        other = misteroverrides.mount_other_game_cd(script_dir, gGator.game, logger=gGator.logger)
        if other and not own_staged:
            # payload = "otherDosname/filename.ext"
            gGator.logger.log(
                '      override mount_other_game_cd -> /cd/%s' % other)
            rel = other.lstrip('/')
            if letter == 'd':
                return 'imgset ide10 "/cd/' + rel + '"\n'
            return 'imgset ide11 "/cd/' + rel + '"\n'
        if letter == 'd':
            return 'imgset ide10 "/cd/' + gGator.game + '/' + own_base + '"\n'
        else:
            return 'imgset ide11 "/cd/' + gGator.game + '/' + own_base + '"\n'


# Convert floppy file
def convertFloppy(localPath, gGator, letter, emit_command=True):
    # Move bootable file
    # TODO see if we can do makedirs below instead
    os.makedirs(os.path.join(gGator.outputDir, 'floppy'), exist_ok=True)

    if os.path.isdir(localPath):
        return convertMountedFolder(letter, localPath, gGator)
    else:
        gameFloppyDir = os.path.join(gGator.outputDir, 'floppy', gGator.game)
        os.makedirs(gameFloppyDir, exist_ok=True)
        dest = os.path.join(gameFloppyDir, ntpath.basename(localPath))
        if not os.path.exists(localPath):
            # Soft-fail like convertCD: do not abort the whole game when a
            # rewritten imgmount path cannot be resolved (e.g. multi-disk
            # floppies after confconverter drops the dosname folder).
            gGator.logger.log(
                '      <WARNING> floppy source not found for "%s" (%s); '
                'emitting imgset without moving the image'
                % (gGator.game, localPath),
                gGator.logger.WARNING,
            )
        elif os.path.abspath(localPath) != os.path.abspath(dest):
            gGator.logger.log("      move %s to %s folder" % (ntpath.basename(localPath), 'floppy'))
            if os.path.exists(dest):
                os.remove(dest)
            shutil.move(localPath, gameFloppyDir)
        # Modify and return command line (optional for multi-disk siblings)
        if not emit_command:
            return ''
        dev = 'fdd1' if str(letter).lower() == 'b' else 'fdd0'
        return 'imgset ' + dev + ' "/floppy/' + gGator.game + '/' + ntpath.basename(localPath) + '"\n'


# Convert bootdisk file
def convertBootDisk(localPath, gGator):
    # Move bootable file
    # TODO see if we can do makedirs below instead
    os.makedirs(os.path.join(gGator.outputDir, 'bootdisk'), exist_ok=True)

    if os.path.isdir(localPath):
        return convertMountedFolder('c', localPath, gGator)
    else:
        gameBootDiskDir = os.path.join(gGator.outputDir, 'bootdisk', gGator.game)
        os.makedirs(gameBootDiskDir, exist_ok=True)
        gGator.logger.log("      move %s to %s folder" % (ntpath.basename(localPath), 'bootdisk'))
        shutil.move(localPath,
                    os.path.join(gameBootDiskDir, os.path.splitext(ntpath.basename(localPath))[0] + '.vhd'))
        # Modify and return command line
        return 'imgset ide00 "/bootdisk/' + gGator.game + '/' + os.path.splitext(ntpath.basename(localPath))[
            0] + '.vhd' + '"\n'


# Convert mounted or imgmounted folder
def convertMountedFolder(letter, localPath, gGator):
    localPath = localPath.rstrip('\\/')
    base = ntpath.basename(localPath)
    gGator.logger.log("      subst folder %s as %s:" % (base, letter))
    game_out = gGator.getLocalGameOutputDir()
    try:
        rel_fs = os.path.relpath(localPath, game_out)
    except ValueError:
        rel_fs = ''
    if rel_fs and not rel_fs.startswith('..'):
        rel = rel_fs.replace('/', '\\')
    else:
        is_win = gGator.isWin3x() if callable(gGator.isWin3x) else bool(gGator.isWin3x)
        rel = base if is_win else (gGator.game + '\\' + base)
    return (
        'if exist C:\\DOS\\SUBST.EXE subst ' + letter + ': /d\n'
        'if exist C:\\DOS\\SUBST.EXE subst ' + letter + ': .\\' + rel + '\n'
    )


# Create Setup.bat file
def createSetupBat(gGator):
    setupBat = open(os.path.join(gGator.getLocalGameOutputDir(), "3_Setup.bat"), 'w', newline='\r\n')
    setupBat.write('@echo off\n')
    if not gGator.isWin3x:
        setupBat.write('cd %s\n' % gGator.game)
    setupFiles = [file.lower() for file in os.listdir(gGator.getLocalGameDataOutputDir()) if file.lower() in
                  [gGator.game.lower(), 'setsound.exe', 'sound.exe', 'sound.com', 'install.exe', 'install.com',
                   'setup.exe', 'setup.com']]
    if len(setupFiles) <= 1 and os.path.exists(os.path.join(gGator.getLocalGameDataOutputDir(), gGator.game)):
        setupBat.write('cd %s\n' % gGator.game)
    setupBat.write('\n')
    setupBat.write('IF EXIST setsound.exe goto :sound1\n')
    setupBat.write('IF EXIST sound.exe goto :sound2\n')
    setupBat.write('IF EXIST sound.com goto :sound3\n')
    setupBat.write('IF EXIST install.exe goto :install1\n')
    setupBat.write('IF EXIST install.com goto :install2\n')
    setupBat.write('IF EXIST setup.exe goto :setup1\n')
    setupBat.write('IF EXIST setup.com goto :setup2\n')
    setupBat.write('\n')
    setupBat.write(
        'ECHO No setup files were found for this game.  You will need to manually run the appropriate setup in DOS.\n')
    setupBat.write('pause\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':sound1\n')
    setupBat.write('call setsound.exe\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':sound2\n')
    setupBat.write('call sound.exe\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':sound3\n')
    setupBat.write('call sound.com\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':setup1\n')
    setupBat.write('call setup.exe\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':setup2\n')
    setupBat.write('call setup.com\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':install1\n')
    setupBat.write('call install.exe\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':install2\n')
    setupBat.write('call install.com\n')
    setupBat.write('goto :END\n')
    setupBat.write('\n')
    setupBat.write(':END\n')
    setupBat.write('CLS\n')
    setupBat.close()


# Create Edit.bat file
def createEditBat(gGator):
    editBat = open(os.path.join(gGator.getLocalGameOutputDir(), "4_Edit.bat"), 'w', newline='\r\n')
    editBat.write('@echo off\nedit 1_Start.bat\n')
    editBat.close()


# Create about.png
def text2png(scriptDir, text, cover, generatedImgpath):
    if hasattr(Image, 'Resampling'):
        resampleFilter = Image.Resampling.LANCZOS
    else:
        resampleFilter = Image.ANTIALIAS

    def getTextSize(value):
        if hasattr(font, 'getbbox'):
            left, top, right, bottom = font.getbbox(value)
            return right - left, bottom - top
        return font.getsize(value)

    padding = 10
    imageWidth = 200
    textWidth = 640 - imageWidth
    color = "#FFF"
    bgcolor = "#000"
    REPLACEMENT_CHARACTER = u'\uFFFD'
    NEWLINE_REPLACEMENT_STRING = ' ' + REPLACEMENT_CHARACTER + ' '
    # font = ImageFont.truetype('DejaVuSans.ttf', 12)
    font = ImageFont.truetype(os.path.join(scriptDir, 'data', 'mister','DejaVuSans.ttf'), 12)
    text = text.replace('\n', NEWLINE_REPLACEMENT_STRING)

    img = Image.new("RGB", (640, 480), bgcolor)
    draw = ImageDraw.Draw(img)
    # Paste cover in the top right corner
    coverImg = Image.open(os.path.join(cover))
    coverWidth, coverHeight = coverImg.size
    ratio = float(coverHeight) / float(coverWidth)
    newHeight = int(ratio * float(imageWidth))
    img.paste(coverImg.resize((imageWidth, newHeight), resampleFilter), (textWidth - padding, padding))

    lines = []
    line = u""
    line_height = getTextSize('Ag')[1]
    text_height = 0
    for word in text.split():
        if word == REPLACEMENT_CHARACTER:  # give a blank line
            lines.append(line[1:])  # slice the white space in the begining of the line
            line = u""
            lines.append(u"")  # the blank line
            text_height = text_height + line_height
            # Change the text width when we are below coevr height + padding
            if text_height >= (newHeight + padding):
                textWidth = 640
        elif getTextSize(line + ' ' + word)[0] <= (textWidth - padding - padding):
            line += ' ' + word
        else:  # start a new line
            lines.append(line[1:])  # slice the white space in the begining of the line
            line = u""
            # Not done: handle too long words at this point
            line += ' ' + word  # for now, assume no word alone can exceed the line width
            text_height = text_height + line_height
            # Change the text width when we are below coevr height + padding
            if text_height >= (newHeight + padding):
                textWidth = 640

    if len(line) != 0:
        lines.append(line[1:])  # add the last line

    y = padding
    for line in lines:
        draw.text((padding, y), line, color, font=font)
        y += line_height

    img.save(generatedImgpath)
