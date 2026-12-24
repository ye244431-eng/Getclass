#ifndef DistDir
  #define DistDir "..\dist\hnfnu-monitor"
#endif
#ifndef OutputDir
  #define OutputDir "..\release-artifacts"
#endif
#ifndef AppId
  #define AppId "{{7B64C5A1-9E3A-4C7D-8D51-6A9F08E3E210}"
#endif
#ifndef InstallSubDir
  #define InstallSubDir "hnfnu-monitor"
#endif
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
#ifndef ExeName
  #define ExeName "hnfnu-monitor.exe"
#endif
#ifndef OutputBase
  #define OutputBase "hnfnu-monitor-windows-amd64-Setup-" + AppVersion
#endif
#ifndef AppTitle
  #define AppTitle "HNFNU 选课监控工作台"
#endif

[Setup]
AppId={#AppId}
AppName={#AppTitle}
AppVersion={#AppVersion}
AppVerName={#AppTitle} {#AppVersion}
AppPublisher=hnfnu-monitor
DefaultDirName={autopf}\{#InstallSubDir}
DefaultGroupName={#AppTitle}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBase}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\{#ExeName}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式 (Create a desktop shortcut)"; GroupDescription: "附加任务:"

[Files]
Source: "{#DistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\{#AppTitle}"; Filename: "{app}\{#ExeName}"; IconFilename: "{app}\{#ExeName}"
Name: "{group}\卸载 {#AppTitle}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppTitle}"; Filename: "{app}\{#ExeName}"; IconFilename: "{app}\{#ExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#ExeName}"; Description: "立即启动 {#AppTitle}"; Flags: nowait postinstall skipifsilent
