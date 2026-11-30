' Starts The DeskBoard in the background (no window).
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = dir
If Not fso.FileExists(dir & "\.installed-v4") Then
    ' first run: packages not installed yet, so use the normal window once
    sh.Run """" & dir & "\Start Dashboard.bat""", 1, False
Else
    sh.Run "pythonw """ & dir & "\server.py""", 0, False
End If
