@echo off
rem Double-click this file on Windows to open the map mode.
rem Keep ios_loc.py and ios_loc_map.py in the same folder.
where py >nul 2>nul
if %errorlevel%==0 (
  py "%~dp0ios_loc.py" map
) else (
  python "%~dp0ios_loc.py" map
)
echo.
pause
