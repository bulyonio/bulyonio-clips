Unicode true
!include "MUI2.nsh"
!include "dark.nsh"
!define UNKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\BulyonioClips"
Name "Bulyonio Clips: обновление"
OutFile "Bulyonio Clips Update.exe"
RequestExecutionLevel user
SetCompressor /SOLID lzma
!define MUI_ICON "icon.ico"
!define MUI_WELCOMEFINISHPAGE_BITMAP "welcome.bmp"
!define MUI_HEADERIMAGE
!define MUI_HEADERIMAGE_BITMAP "header.bmp"
!define MUI_HEADERIMAGE_RIGHT
!define MUI_WELCOMEPAGE_TEXT "Теперь программа обновляется сама: в настройках появится кнопка проверки обновлений, всё берётся с GitHub и ставится в один клик, с откатом при ошибке.$\r$\n$\r$\nПоиск моментов в VOD стал умнее: ролики растягиваются до полной сцены и режутся по фразам. Настройки сохранятся."
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION Launch
!define MUI_FINISHPAGE_RUN_TEXT "Запустить Bulyonio Clips"
!insertmacro DARKFUNCS ""
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_SHOW DarkInstShow
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_LANGUAGE "Russian"

Var Dir

Function Launch
  SetOutPath "$Dir"
  Exec '"$Dir\python\pythonw.exe" "$Dir\launcher.pyw"'
FunctionEnd

Section
  ReadRegStr $Dir HKCU "${UNKEY}" "InstallLocation"
  StrCmp $Dir "" 0 +3
    MessageBox MB_ICONSTOP "Сначала установите Bulyonio Clips." /SD IDOK
    Abort
  IfFileExists "$Dir\python\python.exe" +3 0
    MessageBox MB_ICONSTOP "Не нашёл программу в $Dir. Закройте Bulyonio Clips, если она открыта." /SD IDOK
    Abort
  SetOutPath "$Dir"
  File app.py
  File transcribe.py
  File launcher.pyw
  File updater.py
  File vod.py
  SetOutPath "$Dir\models"
  File "models\yamnet.tflite"
  RMDir /r "$Dir\python\Lib\site-packages\ai_edge_litert"
  SetOutPath "$Dir\python\Lib\site-packages\ai_edge_litert"
  File /r "litert\ai_edge_litert\*.*"
  RMDir /r "$Dir\libs"
  SetOutPath "$Dir\libs"
  File /r "libs/*.*"
  SetOutPath "$Dir"
  RMDir /r "$Dir\static"
  SetOutPath "$Dir\static"
  File /r "static/*.*"
SectionEnd
