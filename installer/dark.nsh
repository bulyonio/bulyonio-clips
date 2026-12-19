; Тёмное оформление установщика: чёрный фон, светлый текст, фиолетовая полоса прогресса,
; тёмная рамка окна с фиолетовой обводкой (Windows 11) и тёмные кнопки
!include "WinMessages.nsh"
!define MUI_BGCOLOR 0A0A0F
!define MUI_TEXTCOLOR FFFFFF
!define MUI_FORCECLASSICCONTROLS   ; чтобы текст у галочки на последней странице был светлым
!define MUI_CUSTOMFUNCTION_GUIINIT DarkGuiInit
!define MUI_CUSTOMFUNCTION_UNGUIINIT un.DarkGuiInit

!macro DARKFUNCS P
Function ${P}DarkButtons
  ; $0 = окно, у которого красим кнопки
  GetDlgItem $1 $0 1
  System::Call 'uxtheme::SetWindowTheme(i r1, w "DarkMode_Explorer", i 0)'
  GetDlgItem $1 $0 2
  System::Call 'uxtheme::SetWindowTheme(i r1, w "DarkMode_Explorer", i 0)'
  GetDlgItem $1 $0 3
  System::Call 'uxtheme::SetWindowTheme(i r1, w "DarkMode_Explorer", i 0)'
FunctionEnd

Function ${P}DarkGuiInit
  SetCtlColors $HWNDPARENT "" 0x0A0A0F
  GetDlgItem $0 $HWNDPARENT 1028
  SetCtlColors $0 0x7a7a88 0x0A0A0F
  GetDlgItem $0 $HWNDPARENT 1256
  SetCtlColors $0 0x7a7a88 0x0A0A0F
  ; рамка окна: тёмный заголовок и фиолетовая обводка (Windows 11, на старых системах тихо не сработает)
  System::Call 'dwmapi::DwmSetWindowAttribute(i $HWNDPARENT, i 20, *i 1, i 4)'
  System::Call 'dwmapi::DwmSetWindowAttribute(i $HWNDPARENT, i 35, *i 0x0F0A0A, i 4)'
  System::Call 'dwmapi::DwmSetWindowAttribute(i $HWNDPARENT, i 36, *i 0xFFFFFF, i 4)'
  System::Call 'dwmapi::DwmSetWindowAttribute(i $HWNDPARENT, i 34, *i 0xF755A8, i 4)'
  StrCpy $0 $HWNDPARENT
  Call ${P}DarkButtons
FunctionEnd

Function ${P}DarkInstShow
  FindWindow $0 "#32770" "" $HWNDPARENT
  SetCtlColors $0 "" 0x0A0A0F
  GetDlgItem $1 $0 1006
  SetCtlColors $1 0xFFFFFF 0x0A0A0F
  GetDlgItem $1 $0 1004
  System::Call 'uxtheme::SetWindowTheme(i r1, w " ", w " ")'
  SendMessage $1 0x2001 0 0x261b1b
  SendMessage $1 0x409 0 0xF755A8
FunctionEnd
!macroend
