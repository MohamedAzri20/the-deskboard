' Makes The DeskBoard start hidden every time you sign in to Windows.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
startup = sh.SpecialFolders("Startup")
' remove the shortcut older versions made (they were called "Desk Dashboard")
If fso.FileExists(startup & "\Desk Dashboard.lnk") Then fso.DeleteFile startup & "\Desk Dashboard.lnk"
Set lnk = sh.CreateShortcut(startup & "\The DeskBoard.lnk")
lnk.TargetPath = "wscript.exe"
lnk.Arguments = """" & dir & "\Start Hidden.vbs"""
lnk.WorkingDirectory = dir
lnk.Description = "The DeskBoard"
lnk.Save
MsgBox "Done. The DeskBoard will start automatically (hidden) when you sign in to Windows.", 64, "The DeskBoard"
