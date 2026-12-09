@echo off
setlocal EnableExtensions
title The DeskBoard - Setup
cd /d "%~dp0"
echo.
echo  ===========================================
echo    The DeskBoard - one-time setup
echo  ===========================================
echo.

rem --- running straight from inside the zip? Windows puts it in a temp folder that gets deleted.
echo "%~dp0" | findstr /i "\\AppData\\Local\\Temp\\" >nul && goto :notunzipped
if not exist "server.py" goto :notunzipped

rem ================= 1. Python =================
echo  [1/4] Python
set "PY="
python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 && set "PY=python"
if defined PY goto :havepython
where winget >nul 2>&1 || goto :nowinget
echo        Not found - installing Python 3.12 (a few minutes, Windows may ask for permission)...
rem PrependPath=1 puts Python on PATH so the Start / Autostart files can find it later
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements --override "/quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1"
set "PYDIR=%LOCALAPPDATA%\Programs\Python\Python312"
if not exist "%PYDIR%\python.exe" goto :pyfailed
rem this window doesn't see the new PATH yet, so add it here too
set "PATH=%PYDIR%;%PYDIR%\Scripts;%PATH%"
set "PY=python"
:havepython
for /f "delims=" %%v in ('python --version 2^>^&1') do echo        OK - %%v

rem ================= 2. adb (Google's Android platform-tools) =================
echo.
echo  [2/4] Android tools (adb)
if exist "platform-tools\adb.exe" (
    echo        OK - already here
    goto :haveadb
)
echo        Downloading from Google (about 7 MB)...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; $z=Join-Path $env:TEMP 'deskboard-platform-tools.zip'; Invoke-WebRequest -UseBasicParsing 'https://dl.google.com/android/repository/platform-tools-latest-windows.zip' -OutFile $z; Expand-Archive -Force -Path $z -DestinationPath (Get-Location).Path; Remove-Item $z"
if not exist "platform-tools\adb.exe" goto :adbfailed
rem check adb.exe carries Google's digital signature (warning only)
powershell -NoProfile -ExecutionPolicy Bypass -Command "$s=Get-AuthenticodeSignature (Join-Path (Get-Location).Path 'platform-tools\adb.exe'); if ($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject -notmatch 'Google') { exit 3 }" || echo        Note: couldn't confirm Google's signature on adb.exe - it was downloaded straight from dl.google.com.
echo        OK - downloaded
:haveadb

rem ================= 3. Python packages =================
echo.
echo  [3/4] Python packages (one time)
rem same marker the Start files use: once it exists they skip this step
python -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto :pipfailed
echo done> .installed-v4
echo        OK

rem ================= 4. The phone =================
echo.
echo  [4/4] The phone (Android)
echo.
echo        On the phone:
echo          1. Settings ^> About phone ^> tap "Build number" 7 times
echo             (Samsung: About phone ^> Software information ^> Build number)
echo          2. Settings ^> Developer options ^> turn on "USB debugging" and "Stay awake"
echo          3. Plug it into this laptop with a DATA cable and tap "Allow" on the phone
echo             (tick "Always allow from this computer")
echo.
echo        Waiting for the phone...   (press S to skip and do this later)
pushd "platform-tools"
adb start-server >nul 2>&1
set "SAID="
:poll
set "STATE="
for /f "skip=1 tokens=2" %%s in ('adb devices 2^>nul') do if not defined STATE set "STATE=%%s"
if /i "%STATE%"=="device" goto :phoneok
if /i "%STATE%"=="unauthorized" if not defined SAID (
    set "SAID=1"
    echo        Phone found - now tap "Allow" on the phone's screen.
)
choice /c sw /t 2 /d w /n >nul
if errorlevel 2 goto :poll
popd
echo        Skipped - plug the phone in later; the dashboard finds it by itself.
goto :start
:phoneok
popd
echo        OK - phone connected

rem ================= start it =================
:start
echo.
netstat -ano | findstr /r /c:":8765 .*LISTENING" >nul && (
    echo  The DeskBoard is already running.
    goto :autostart
)
echo  Starting The DeskBoard...
start "" wscript.exe "%~dp0Start Hidden.vbs"
set /a T=0
:waitstart
timeout /t 1 /nobreak >nul
netstat -ano | findstr /r /c:":8765 .*LISTENING" >nul && goto :started
set /a T+=1
if %T% lss 25 goto :waitstart
echo.
echo  It didn't start. Double-click "Start Dashboard.bat" to see the error,
echo  or open dashboard.log in this folder.
goto :end
:started
echo  Running! It opens on the phone by itself in a few seconds.
echo  On the phone: Chrome menu ^> "Install app" so it opens full screen.

:autostart
echo.
choice /c yn /m "  Start The DeskBoard automatically when you sign in to Windows"
if errorlevel 2 goto :done
wscript.exe "%~dp0Enable Autostart.vbs"
:done
echo.
echo  All set. Day to day:  Start Hidden.vbs = start,  Stop Dashboard.bat = stop.
echo  Updates: on the phone, Settings ^> Updates.
goto :end

rem ================= problems =================
:notunzipped
echo  Please unzip the download first (right-click the zip ^> Extract All),
echo  then run Setup.bat from the unzipped folder.
goto :end
:nowinget
echo  Python isn't installed and this Windows can't install it by itself (no winget).
echo  Install it from https://www.python.org/downloads/ - tick "Add python.exe to PATH" -
echo  then run Setup.bat again.
goto :end
:pyfailed
echo  Python didn't install. Install it from https://www.python.org/downloads/
echo  (tick "Add python.exe to PATH"), then run Setup.bat again.
goto :end
:adbfailed
echo  Couldn't download the Android tools. Check the internet connection and run Setup.bat again,
echo  or download "SDK Platform-Tools for Windows" from Google and unzip it into this folder.
goto :end
:pipfailed
echo  Installing the Python packages failed (see the messages above).
echo  Check the internet connection and run Setup.bat again.
goto :end

:end
echo.
pause
endlocal
