Unicode true
RequestExecutionLevel user
Name "二代测试工具 V1.2.0"
OutFile "dist\installer\ErDaiTestTools-1.2.0-Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\ErDaiTestTools"
InstallDirRegKey HKCU "Software\ErDaiTestTools" "InstallDir"
SetCompressor lzma
SetDatablockOptimize on
ShowInstDetails show
ShowUninstDetails show
VIProductVersion "1.2.0.0"
VIAddVersionKey /LANG=2052 "ProductName" "二代测试工具"
VIAddVersionKey /LANG=2052 "FileDescription" "二代测试工具安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "1.2.0"
VIAddVersionKey /LANG=2052 "ProductVersion" "1.2.0"
VIAddVersionKey /LANG=2052 "LegalCopyright" ""

!include "MUI2.nsh"
!define MUI_ICON "assets\app-icon.ico"
!define MUI_UNICON "assets\app-icon.ico"
!define MUI_WELCOMEFINISHPAGE_BITMAP "assets\install-wizard.bmp"
!define MUI_UNWELCOMEFINISHPAGE_BITMAP "assets\install-wizard.bmp"
!define MUI_ABORTWARNING
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE VerifyInstallDirectory
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\二代测试工具.exe"
!define MUI_FINISHPAGE_RUN_NOTCHECKED
!define MUI_FINISHPAGE_RUN_TEXT "打开二代测试工具"
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_UNPAGE_FINISH
!insertmacro MUI_LANGUAGE "SimpChinese"

Var WebViewPresent

Function .onInit
  SetShellVarContext current
  System::Call 'kernel32::IsWow64Process2(p -1, *i.r0, *i.r1) i.r2'
  IntCmp $1 34404 architecture_ok unsupported unsupported
architecture_ok:
  SetRegView 64
  ReadRegStr $0 HKLM "SOFTWARE\Microsoft\Windows NT\CurrentVersion" "CurrentBuildNumber"
  SetRegView 32
  IntCmp $0 18362 supported unsupported supported
unsupported:
  MessageBox MB_ICONSTOP "需要 Windows 10 1903 或更新版本的 64 位 Intel/AMD 设备。"
  SetErrorLevel 1
  Abort
supported:
FunctionEnd

Function VerifyInstallDirectory
  GetFullPathName $0 "$INSTDIR"
  GetFullPathName $1 "$INSTDIR\.."
  StrCmp $0 $1 invalid_directory valid_directory
invalid_directory:
  MessageBox MB_ICONSTOP "请选择独立的程序目录，不能直接安装到磁盘根目录。"
  Abort
valid_directory:
FunctionEnd

Function CheckWebView2
  StrCpy $WebViewPresent 0
  ; Microsoft's machine-wide runtime registration is in the 32-bit registry view.
  SetRegView 32
  ReadRegStr $0 HKLM "SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" "pv"
  StrCmp $0 "" check_user
  StrCmp $0 "0.0.0.0" check_user
  StrCpy $WebViewPresent 1
  Return
check_user:
  ReadRegStr $0 HKCU "SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" "pv"
  StrCmp $0 "" done
  StrCmp $0 "0.0.0.0" done
  StrCpy $WebViewPresent 1
done:
FunctionEnd

Function EnsureWebView2
  Call CheckWebView2
  StrCmp $WebViewPresent 1 ready
  DetailPrint "正在安装 WebView2 运行依赖，请稍候……"
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  SetCompress off
  File /oname=WebView2Runtime.exe "installer\vendor\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
  SetCompress auto
  ClearErrors
  ExecWait '"$PLUGINSDIR\WebView2Runtime.exe" /silent /install' $0
  IfErrors failed
  StrCmp $0 3010 reboot
  Call CheckWebView2
  StrCmp $WebViewPresent 1 ready failed
reboot:
  SetRebootFlag true
  Call CheckWebView2
  StrCmp $WebViewPresent 1 ready failed
failed:
  MessageBox MB_ICONSTOP "WebView2 安装未完成（返回码：$0）。请检查磁盘空间、系统权限或公司的软件限制后重试。"
  SetErrorLevel 2
  Abort
ready:
FunctionEnd

Section "二代测试工具" MainSection
  Call EnsureWebView2
  ClearErrors
  SetOutPath "$INSTDIR"
  File "dist\v1.2.0\二代测试工具.exe"
  File "README.md"
  SetOutPath "$INSTDIR\assets"
  File "assets\app-icon.ico"
  File "assets\app-icon.png"
  SetOutPath "$INSTDIR\scripts\navigation"
  File "scripts\navigation\goal_accuracy_test.py"
  SetOutPath "$INSTDIR\scripts\cruise"
  File "scripts\cruise\goal_accuracy.sh"
  File "scripts\cruise\path_deviation.sh"
  SetOutPath "$INSTDIR\scripts\resources"
  File /oname=device_monitor.py "navdesk\vendor\device_monitor.py"
  SetOutPath "$INSTDIR\native"
  File "native\bin\NavDeskRecorder.exe"
  File "native\NOTICE.md"
  SetOutPath "$INSTDIR\licenses"
  File "licenses\*.txt"
  IfErrors payload_failed
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateDirectory "$SMPROGRAMS\二代测试工具"
  CreateShortcut "$DESKTOP\二代测试工具.lnk" "$INSTDIR\二代测试工具.exe" "" "$INSTDIR\assets\app-icon.ico"
  CreateShortcut "$SMPROGRAMS\二代测试工具\二代测试工具.lnk" "$INSTDIR\二代测试工具.exe" "" "$INSTDIR\assets\app-icon.ico"
  CreateShortcut "$SMPROGRAMS\二代测试工具\卸载二代测试工具.lnk" "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "Software\ErDaiTestTools" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "DisplayName" "二代测试工具"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "DisplayVersion" "1.2.0"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "DisplayIcon" "$INSTDIR\assets\app-icon.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "QuietUninstallString" '$\"$INSTDIR\Uninstall.exe$\" /S'
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "NoModify" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "NoRepair" 1
  WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools" "EstimatedSize" 30000
  Goto installed
payload_failed:
  MessageBox MB_ICONSTOP "程序文件安装不完整。请关闭正在运行的二代测试工具，并检查目录权限后重新安装。"
  SetErrorLevel 3
  Abort
installed:
SectionEnd

Function un.onInit
  SetShellVarContext current
  SetRegView 32
FunctionEnd

Section "Uninstall"
  SetOutPath "$TEMP"
  Delete "$DESKTOP\二代测试工具.lnk"
  Delete "$SMPROGRAMS\二代测试工具\二代测试工具.lnk"
  Delete "$SMPROGRAMS\二代测试工具\卸载二代测试工具.lnk"
  RMDir "$SMPROGRAMS\二代测试工具"
  Delete "$INSTDIR\二代测试工具.exe"
  Delete "$INSTDIR\README.md"
  Delete "$INSTDIR\assets\app-icon.ico"
  Delete "$INSTDIR\assets\app-icon.png"
  Delete "$INSTDIR\scripts\navigation\goal_accuracy_test.py"
  Delete "$INSTDIR\scripts\cruise\goal_accuracy.sh"
  Delete "$INSTDIR\scripts\cruise\path_deviation.sh"
  Delete "$INSTDIR\scripts\resources\device_monitor.py"
  Delete "$INSTDIR\native\NavDeskRecorder.exe"
  Delete "$INSTDIR\native\NOTICE.md"
  Delete "$INSTDIR\licenses\*.txt"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR\assets"
  RMDir "$INSTDIR\scripts\navigation"
  RMDir "$INSTDIR\scripts\cruise"
  RMDir "$INSTDIR\scripts\resources"
  RMDir "$INSTDIR\scripts"
  RMDir "$INSTDIR\native"
  RMDir "$INSTDIR\licenses"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "Software\ErDaiTestTools"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ErDaiTestTools"
  ; User configuration, reports, recordings and the shared WebView2 runtime are retained.
SectionEnd
