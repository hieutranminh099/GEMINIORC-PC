using System.Diagnostics;
using System.Net.Http.Headers;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace GeminiORC;

internal static class Program
{
    [STAThread]
    private static void Main(string[] args)
    {
        ApplicationConfiguration.Initialize();
        var root = AppContext.BaseDirectory;
        if (args.Length != 0 && (args.Length != 2 || args[0] != "--data-dir"))
        {
            MessageBox.Show("Cú pháp: GeminiORC.exe [--data-dir <thư mục>]", "Gemini ORC");
            return;
        }

        var data = Path.GetFullPath(args.Length == 0 ? Path.Combine(root, "data") : args[1]);
        var user = System.Security.Principal.WindowsIdentity.GetCurrent().User?.Value;
        var identity = Convert.ToHexString(SHA256.HashData(
            Encoding.UTF8.GetBytes($"{user}|{Path.TrimEndingDirectorySeparator(data).ToUpperInvariant()}")));
        using var singleWindow = new Mutex(false, $"Local\\GeminiORC-{identity}");
        try
        {
            if (!singleWindow.WaitOne(0))
            {
                MessageBox.Show("Gemini ORC đã mở cho thư mục phim này.", "Gemini ORC");
                return;
            }
        }
        catch (AbandonedMutexException)
        {
            // The previous window exited before releasing the mutex.
        }

        try
        {
            using var window = new DesktopWindow(root, data);
            Application.Run(window);
        }
        finally
        {
            singleWindow.ReleaseMutex();
        }
    }
}

internal sealed class DesktopWindow : Form
{
    private sealed record Connection(
        [property: JsonPropertyName("url")] string Url,
        [property: JsonPropertyName("owns_server")] bool OwnsServer);

    private static readonly HttpClient Http = new(new HttpClientHandler
    {
        AllowAutoRedirect = false,
        UseProxy = false
    }) { Timeout = TimeSpan.FromSeconds(5) };
    private readonly WebView2 view = new() { Dock = DockStyle.Fill, Visible = false };
    private readonly Label status = new()
    {
        Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter,
        Text = "Đang mở Gemini ORC…", ForeColor = Color.White
    };
    private readonly string root;
    private readonly string data;
    private Process? backend;
    private Task? startup;
    private Uri? address;
    private bool ownsServer;
    private bool closing;
    private bool stopped;

    public DesktopWindow(string root, string data)
    {
        this.root = root;
        this.data = data;
        Text = "Gemini ORC";
        var iconPath = Path.Combine(root, "windows-server", "static", "app.ico");
        if (File.Exists(iconPath)) Icon = new Icon(iconPath);
        MinimumSize = new Size(800, 570);
        Size = new Size(1200, 820);
        StartPosition = FormStartPosition.CenterScreen;
        BackColor = Color.FromArgb(17, 24, 39);
        Controls.Add(status);
        Controls.Add(view);
        Shown += (_, _) => startup = OpenAsync();
        FormClosing += OnClosing;
    }

    private async Task OpenAsync()
    {
        try
        {
            var environment = await CoreWebView2Environment.CreateAsync(
                userDataFolder: Path.Combine(data, ".desktop-webview"));
            if (closing) return;
            await view.EnsureCoreWebView2Async(environment);
            if (closing) return;

            var info = new ProcessStartInfo(Path.Combine(root, "build", "python312", "python.exe"))
            {
                WorkingDirectory = root, UseShellExecute = false, CreateNoWindow = true,
                RedirectStandardOutput = true
            };
            info.ArgumentList.Add(Path.Combine(root, "scripts", "run_personal_video.py"));
            info.ArgumentList.Add("--desktop");
            info.ArgumentList.Add("--data-dir");
            info.ArgumentList.Add(data);
            backend = Process.Start(info) ?? throw new InvalidOperationException("Không mở được bộ xử lý video.");
            using var limit = new CancellationTokenSource(TimeSpan.FromSeconds(20));
            var line = await backend.StandardOutput.ReadLineAsync(limit.Token);
            var connection = line is null ? null : JsonSerializer.Deserialize<Connection>(line);
            if (connection is null ||
                !Uri.TryCreate(connection.Url, UriKind.Absolute, out var localAddress) ||
                localAddress.Scheme != "http" || localAddress.Host != "127.0.0.1" ||
                localAddress.AbsolutePath != "/" || !string.IsNullOrEmpty(localAddress.UserInfo) ||
                !Regex.IsMatch(localAddress.Fragment, @"^#access=[A-Za-z0-9_-]{43}$"))
            {
                throw new InvalidOperationException("Không kết nối được bộ xử lý video. Hãy thử mở lại ứng dụng.");
            }
            address = localAddress;
            ownsServer = connection.OwnsServer;
            if (closing) return;

            var origin = address.GetLeftPart(UriPartial.Authority);
            var core = view.CoreWebView2;
            core.Settings.AreDevToolsEnabled = false;
            await core.AddScriptToExecuteOnDocumentCreatedAsync(
                $"window.__GEMINI_ORC_DESKTOP__ = {{ ownsServer: {(ownsServer ? "true" : "false")} }};");
            core.NavigationStarting += (_, e) =>
            {
                if (Uri.TryCreate(e.Uri, UriKind.Absolute, out var requested) &&
                    requested.GetLeftPart(UriPartial.Authority) == origin) return;
                e.Cancel = true;
                OpenExternal(e.Uri);
            };
            core.NewWindowRequested += (_, e) =>
            {
                e.Handled = true;
                OpenExternal(e.Uri);
            };
            core.NavigationCompleted += (_, e) =>
            {
                status.Visible = !e.IsSuccess;
                view.Visible = e.IsSuccess;
                if (!e.IsSuccess) status.Text = "Không tải được giao diện Gemini ORC.";
            };
            core.Navigate(address.AbsoluteUri);
        }
        catch (Exception error)
        {
            if (!closing)
            {
                status.Text = error is WebView2RuntimeNotFoundException
                    ? "Cần cài Microsoft Edge WebView2 Runtime để mở Gemini ORC."
                    : "Không mở được Gemini ORC. Hãy mở ứng dụng từ thư mục đã cài đặt.";
            }
        }
    }

    private void OpenExternal(string uri)
    {
        if (!Uri.TryCreate(uri, UriKind.Absolute, out var link) || link.Scheme != "https") return;
        try { Process.Start(new ProcessStartInfo(link.AbsoluteUri) { UseShellExecute = true }); }
        catch (System.ComponentModel.Win32Exception)
        {
            MessageBox.Show("Không mở được liên kết trong trình duyệt mặc định.", Text);
        }
    }

    private async void OnClosing(object? sender, FormClosingEventArgs args)
    {
        if (stopped) return;
        args.Cancel = true;
        if (closing) return;
        closing = true;
        if (ownsServer)
        {
            status.Text = "Đang lưu tiến độ và đóng Gemini ORC…";
            view.Visible = false;
            status.Visible = true;
        }
        await Task.Yield();
        await (startup ?? Task.CompletedTask);
        try
        {
            if (backend is { HasExited: false } && ownsServer && address is not null)
            {
                using var request = new HttpRequestMessage(HttpMethod.Post, new Uri(address, "/api/close"));
                request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", address.Fragment[8..]);
                using var response = await Http.SendAsync(request);
                response.EnsureSuccessStatusCode();
                using var grace = new CancellationTokenSource(TimeSpan.FromSeconds(8));
                await backend.WaitForExitAsync(grace.Token);
            }
        }
        catch (Exception error) when (error is HttpRequestException or OperationCanceledException)
        {
            // The backend owns checkpoint cleanup. Leave it time to finish.
        }
        finally
        {
            backend?.Dispose();
            stopped = true;
            Close();
        }
    }
}
