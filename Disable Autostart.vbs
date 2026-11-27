' Stops The DeskBoard from starting automatically.
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
startup = sh.SpecialFolders("Startup")
found = False
For Each name In Array("The DeskBoard.lnk", "Desk Dashboard.lnk")
    If fso.FileExists(startup & "\" & name) Then
        fso.DeleteFile startup & "\" & name
        found = True
    End If
Next
If found Then
    MsgBox "Autostart turned off.", 64, "The DeskBoard"
Else
    MsgBox "Autostart was already off.", 64, "The DeskBoard"
End If
