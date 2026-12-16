[Setup]
AppName=定位助手
AppVersion=2.1.1
DefaultDirName={autopf}\LocAssistant
DefaultGroupName=定位助手
OutputDir=dist\installer
OutputBaseFilename=定位助手-Setup
Compression=lzma2
SolidCompression=yes
ArchitecturesInstallIn64BitMode=x64compatible

[Files]
Source: "dist\loc-assistant\*"; DestDir: "{app}"; Flags: recursesubdirs

[Icons]
Name: "{group}\定位助手"; Filename: "{app}\loc-assistant.exe"
Name: "{autodesktop}\定位助手"; Filename: "{app}\loc-assistant.exe"

[Run]
Filename: "{app}\loc-assistant.exe"; Description: "打开定位助手"; Flags: nowait postinstall skipifsilent
; 装完自动删掉安装包本身，不留残余
Filename: "{cmd}"; Parameters: "/c ping -n 3 127.0.0.1 >nul & del ""{srcexe}"""; Flags: runhidden nowait
