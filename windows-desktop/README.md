# Gemini ORC desktop for Windows

Open `GeminiORC.exe` from the installed Gemini ORC folder. The Windows window uses WebView2 and starts the existing local Python video service. Closing the window asks a service started by that window to save progress and shut down. If another launcher already opened the project folder, the desktop window connects to that session.

Build on Windows with the .NET 10 SDK:

```powershell
dotnet publish windows-desktop/GeminiORC.csproj -c Release -r win-x64 --self-contained true -o build/desktop-publish
```

Copy the published files to the root of the Windows app bundle, alongside `scripts` and `windows-server`. The bundle also requires `build/python312`, `build/pydeps`, FFmpeg/ffprobe and Microsoft Edge WebView2 Runtime. Desktop and the portable launcher use the same `data` folder. Use `GeminiORC.exe --data-dir <folder>` to open a separate test workspace.
