Set objShell = CreateObject("WScript.Shell")
objShell.CurrentDirectory = "c:\Users\zero\.gemini\antigravity\scratch\dexscreener-elysium-bot"
objShell.Run """c:\Users\zero\.gemini\antigravity\scratch\dexscreener-elysium-bot\.venv\Scripts\pythonw.exe"" tools\pull_learning_snapshot.py", 0, False
