#define MyAppName "定位助手"
#ifndef MyBuildDir
  #define MyBuildDir "dist\DingWeiZhuShou"
#endif
#ifndef MyInstallerDir
  #define MyInstallerDir "dist\installer"
#endif
#define MyAppVersion GetStringFileInfo(MyBuildDir + "\定位助手.exe", "ProductVersion")
#define MyAppPublisher "定位助手"
#define MyAppExeName "定位助手.exe"

[Setup]
AppId={{3D4A518F-1113-49F3-A1CE-253F81C0C169}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
OutputDir={#MyInstallerDir}
OutputBaseFilename=定位助手-Setup
Compression=lzma
SolidCompression=yes
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64
WizardStyle=modern

[Files]
Source: "{#MyBuildDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autodesktop}\定位助手"; Filename: "{app}\{#MyAppExeName}"; Parameters: "map"; WorkingDir: "{app}"
Name: "{group}\定位助手（地图模式）"; Filename: "{app}\{#MyAppExeName}"; Parameters: "map"; WorkingDir: "{app}"
Name: "{group}\定位助手（命令行）"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Parameters: "map"; Description: "打开地图模式"; Flags: nowait postinstall skipifsilent
