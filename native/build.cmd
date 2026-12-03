@echo off
setlocal
cd /d "%~dp0"
where /q cl.exe
if errorlevel 1 (
  for /f "tokens=*" %%i in ('"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe" -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath') do set "VS=%%i"
  call :setup
  if errorlevel 1 exit /b 1
)
if not exist bin mkdir bin
if not exist vendor\wcap\shaders mkdir vendor\wcap\shaders
for %%s in (ResizePassH ResizePassV ResizeLinearPassH ResizeLinearPassV ConvertSinglePass ConvertPass1 ConvertPass2) do (
  call :shader %%s
  if errorlevel 1 exit /b 1
)
cl.exe /nologo /MT /O2 /Gy /std:c11 /experimental:c11atomics /W3 recorder.c /Febin\NavDeskRecorder.exe /Fobin\recorder.obj /link /INCREMENTAL:NO /OPT:REF /OPT:ICF /SUBSYSTEM:CONSOLE /MANIFEST:EMBED /MANIFESTINPUT:vendor\wcap\wcap.manifest
exit /b %errorlevel%
:setup
if "%VS%"=="" exit /b 1
call "%VS%\Common7\Tools\VsDevCmd.bat" -arch=x64 -host_arch=x64 -startdir=none -no_logo
exit /b %errorlevel%
:shader
if exist vendor\wcap\shaders\%1.h exit /b 0
fxc.exe /nologo /O3 /Qstrip_reflect /Qstrip_debug /Qstrip_priv /WX /Ges /T cs_5_0 /E %1 /Fo vendor\wcap\shaders\%1.dxbc vendor\wcap\wcap_shaders.hlsl
if errorlevel 1 exit /b 1
fxc.exe /nologo /compress /Vn %1ShaderBytes /Fo vendor\wcap\shaders\%1.dcs /Fh vendor\wcap\shaders\%1.h vendor\wcap\shaders\%1.dxbc
exit /b %errorlevel%
