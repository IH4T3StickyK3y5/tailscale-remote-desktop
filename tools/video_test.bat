@echo off
setlocal EnableDelayedExpansion
rem Hardware video diagnostic. Run on the HOST PC (the one being viewed), sitting at it.
rem Runs 4 x 10-second FFmpeg captures and counts the frames each one produces.
rem Results go to %TEMP%\rd_video_test\summary.txt (plus one log per test).

where ffmpeg >nul 2>nul || ( echo [!] ffmpeg isn't on PATH. Install it: winget install Gyan.FFmpeg & pause & exit /b 1 )
tasklist /fi "imagename eq ffmpeg.exe" | find /i "ffmpeg.exe" >nul && (
  echo [!] FFmpeg is already running. Quit Remote Desktop from its tray icon first, then run this again.
  pause & exit /b 1
)

set "OUT=%TEMP%\rd_video_test"
if not exist "%OUT%" mkdir "%OUT%"
cd /d "%OUT%"

echo.
echo  Before you start: open a YouTube video in a NORMAL window (not fullscreen) on your main screen
echo  and press play. Leave it playing for the whole test (about 50 seconds).
echo.
pause

ffmpeg -hide_banner -version > version.txt 2>&1
echo Remote Desktop video test > summary.txt
for /f "delims=" %%v in ('ffmpeg -hide_banner -version ^| findstr /b "ffmpeg version"') do echo %%v>> summary.txt
echo.>> summary.txt

set "NV=-c:v h264_nvenc -preset p1 -tune ull -zerolatency 1 -delay 0 -rc vbr -b:v 8000k -maxrate 12000k -bufsize 8000k -profile:v high"
set "TAIL=-bf 0 -g 100000 -force_key_frames expr:gte(t,n_forced*2) -an"
set "FLV=-fps_mode passthrough -f flv -flvflags no_duration_filesize -flush_packets 1"
set "SRC=ddagrab=output_idx=0:framerate=30:draw_mouse=0"

call :run A_app_pipeline   "%SRC%:dup_frames=0" "%NV% %TAIL% %FLV% -y A.flv"
call :run B_constant_30fps "%SRC%"              "%NV% %TAIL% %FLV% -y B.flv"
call :run C_capture_only   "%SRC%:dup_frames=0" "-vf hwdownload,format=bgra -f null -"
call :run D_software_x264  "%SRC%:dup_frames=0" "-vf hwdownload,format=bgra -c:v libx264 -preset ultrafast -tune zerolatency -pix_fmt yuv420p -b:v 8000k %TAIL% %FLV% -y D.flv"

echo.
type summary.txt
echo.
echo Done. Send summary.txt and the four *_log.txt files from:
echo   %OUT%
explorer "%OUT%"
pause
exit /b 0

:run
echo.
echo === %~1  (10 s, keep the video playing) ===
if exist "%~1_progress.txt" del "%~1_progress.txt"
start "" /b ffmpeg -hide_banner -loglevel verbose -nostdin -progress "%~1_progress.txt" -stats_period 1 -f lavfi -i "%~2" %~3 2> "%~1_log.txt"
timeout /t 10 /nobreak >nul
taskkill /im ffmpeg.exe /f >nul 2>nul
timeout /t 1 /nobreak >nul
set "PERSEC="
set "LAST=0"
if exist "%~1_progress.txt" (
  for /f "tokens=2 delims==" %%f in ('findstr /b "frame=" "%~1_progress.txt"') do (
    set "LAST=%%f"
    set "PERSEC=!PERSEC! %%f"
  )
)
echo     frames: !LAST!   (running total each second:!PERSEC!)
echo %~1: !LAST! frames in 10 s   per-second totals:!PERSEC!>> summary.txt
exit /b 0
