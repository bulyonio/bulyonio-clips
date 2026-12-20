Unicode true
!include "MUI2.nsh"
!include "dark.nsh"

!define APP "Bulyonio Clips"
!define UNKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\BulyonioClips"

Name "${APP}"
OutFile "Bulyonio Clips Setup.exe"
InstallDir "$LOCALAPPDATA\Programs\${APP}"
RequestExecutionLevel user
ShowInstDetails nevershow
SetCompressor /SOLID lzma
SetCompressorDictSize 64

!define MUI_ICON "icon.ico"
!define MUI_UNICON "icon.ico"
!define MUI_ABORTWARNING
!define MUI_WELCOMEFINISHPAGE_BITMAP "welcome.bmp"
!define MUI_UNWELCOMEFINISHPAGE_BITMAP "welcome.bmp"
!define MUI_HEADERIMAGE
!define MUI_HEADERIMAGE_BITMAP "header.bmp"
!define MUI_HEADERIMAGE_UNBITMAP "header.bmp"
!define MUI_HEADERIMAGE_RIGHT
!define MUI_WELCOMEPAGE_TITLE "Bulyonio Clips"
!define MUI_WELCOMEPAGE_TEXT "Нарезка вертикальных роликов из клипов Twitch: обрезка, текст, субтитры с анимациями и экспорт в высоком качестве.$\r$\n$\r$\nИнтернет для установки не нужен, всё уже внутри этого файла. Нажмите «Установить», через минуту на рабочем столе появится ярлык."
!define MUI_FINISHPAGE_TITLE "Всё готово"
!define MUI_FINISHPAGE_TEXT "Bulyonio Clips установлен. Ярлык лежит на рабочем столе.$\r$\n$\r$\nГотовые ролики сохраняются в папку «Видео\Bulyonio Clips»."
!define MUI_FINISHPAGE_RUN
!define MUI_FINISHPAGE_RUN_FUNCTION Launch
!define MUI_FINISHPAGE_RUN_TEXT "Запустить ${APP}"
BrandingText "${APP}"
Caption "Установка ${APP}"
VIProductVersion "1.0.0.0"
VIAddVersionKey /LANG=1049 "ProductName" "${APP}"
VIAddVersionKey /LANG=1049 "FileDescription" "Установка ${APP}"
VIAddVersionKey /LANG=1049 "FileVersion" "1.0.0.0"
VIAddVersionKey /LANG=1049 "LegalCopyright" "Bulyonio"
!insertmacro DARKFUNCS ""
!insertmacro DARKFUNCS "un."
!insertmacro MUI_PAGE_WELCOME
!define MUI_PAGE_CUSTOMFUNCTION_SHOW DarkInstShow
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!define MUI_PAGE_CUSTOMFUNCTION_SHOW un.DarkInstShow
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "Russian"

Function Launch
  SetOutPath "$INSTDIR"
  Exec '"$INSTDIR\python\pythonw.exe" "$INSTDIR\launcher.pyw"'
FunctionEnd

Section
  SetOutPath "$INSTDIR"
  DetailPrint "Копирую программу…"
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\static"
  File app.py
  File transcribe.py
  File launcher.pyw
  File updater.py
  File vod.py
  File icon.ico
  File /r static
  File /r models
  File /r libs
  File /r bin
  DetailPrint "Копирую Python и библиотеки…"
  SetOutPath "$INSTDIR\python"
  File /r "/home/claude/offline/winenv/*.*"
  SetOutPath "$INSTDIR"

  DetailPrint "Создаю ярлыки…"
  WriteUninstaller "$INSTDIR\uninstall.exe"
  CreateShortcut "$DESKTOP\${APP}.lnk" "$INSTDIR\python\pythonw.exe" '"$INSTDIR\launcher.pyw"' "$INSTDIR\icon.ico"
  CreateDirectory "$SMPROGRAMS\${APP}"
  CreateShortcut "$SMPROGRAMS\${APP}\${APP}.lnk" "$INSTDIR\python\pythonw.exe" '"$INSTDIR\launcher.pyw"' "$INSTDIR\icon.ico"
  CreateShortcut "$SMPROGRAMS\${APP}\Обновить загрузчик клипов.lnk" "$SYSDIR\cmd.exe" '/k ""$INSTDIR\python\python.exe" -m pip install -U yt-dlp"'
  CreateShortcut "$SMPROGRAMS\${APP}\Удалить.lnk" "$INSTDIR\uninstall.exe"
  WriteRegStr HKCU "${UNKEY}" "DisplayName" "${APP}"
  WriteRegStr HKCU "${UNKEY}" "DisplayIcon" "$INSTDIR\icon.ico"
  WriteRegStr HKCU "${UNKEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNKEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\${APP}.lnk"
  RMDir /r "$SMPROGRAMS\${APP}"
  RMDir /r "$INSTDIR\python"
  RMDir /r "$INSTDIR\static"
  RMDir /r "$INSTDIR\work"
  RMDir /r "$INSTDIR\profile"
  RMDir /r "$INSTDIR\__pycache__"
  Delete "$INSTDIR\*.*"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${UNKEY}"
SectionEnd
