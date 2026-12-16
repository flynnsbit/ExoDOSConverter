@ECHO OFF
REM MiSTer AO486 media mount helper
REM Usage: CALL imgtry <device> <drive_letter> "<first_image>" ["<fallback_image>"]
REM Example: CALL imgtry ide10 D "/cd/7thguest/t7g1.chd" "/cd/7thguest/t7g1.cue"
IF [%1]==[] GOTO END
IF [%3]==[] GOTO END
IF NOT EXIST C:\DRIVERS\IMGSET.EXE GOTO NOIMGSET
C:\DRIVERS\IMGSET.EXE %1 %3 >NUL
IF [%4]==[] GOTO END
IF NOT EXIST C:\DRIVERS\CHKDRV.EXE GOTO FALLBACK
C:\DRIVERS\CHKDRV.EXE %2 >NUL
IF NOT ERRORLEVEL 1 GOTO END
:FALLBACK
C:\DRIVERS\IMGSET.EXE %1 %4 >NUL
GOTO END
:NOIMGSET
ECHO IMGTRY: C:\DRIVERS\IMGSET.EXE not found.
:END
