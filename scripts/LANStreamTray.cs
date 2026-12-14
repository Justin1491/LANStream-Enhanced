using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

internal static class LANStreamTray
{
    const string Home = "http://127.0.0.1:8061/";
    const string Name = "LANStream Enhanced Tray";

    [STAThread]
    static void Main()
    {
        Application.EnableVisualStyles();
        string startup = Environment.GetFolderPath(Environment.SpecialFolder.Startup);
        string target = Path.Combine(startup, Name + ".exe");
        if (!String.Equals(Application.ExecutablePath, target, StringComparison.OrdinalIgnoreCase))
        {
            if (MessageBox.Show("Show LANStream status now and at each Windows sign-in?\n\n" +
                "This copies the monitor to your Startup folder. It does not start or stop the server.",
                Name, MessageBoxButtons.YesNo) != DialogResult.Yes) return;
            try
            {
                if (String.IsNullOrEmpty(startup)) throw new IOException("Startup folder unavailable.");
                if (File.Exists(target))
                {
                    MessageBox.Show("Already installed. To replace it, exit the monitor and remove " + target, Name);
                    return;
                }
                File.Copy(Application.ExecutablePath, target);
                Process.Start(target);
            }
            catch (Exception error) { MessageBox.Show(error.Message, Name); }
            return;
        }

        bool first;
        using (var mutex = new Mutex(false, @"Local\LANStreamEnhancedTray", out first))
        {
            if (!first) return;
            using (var client = new HttpClient(new HttpClientHandler { UseProxy = false, AllowAutoRedirect = false }))
            using (var logo = Icon.ExtractAssociatedIcon(Application.ExecutablePath))
            using (var menu = new ContextMenuStrip())
            using (var tray = new NotifyIcon { Icon = logo, Text = Name + " - Checking", ContextMenuStrip = menu })
            using (var timer = new System.Windows.Forms.Timer { Interval = 100 })
            {
                client.Timeout = TimeSpan.FromSeconds(3);
                client.MaxResponseContentBufferSize = 65536;
                var status = menu.Items.Add("Checking localhost:8061");
                status.Enabled = false;
                menu.Items.Add("Open LANStream", null, delegate { Process.Start(Home); });
                menu.Items.Add("Exit monitor", null, delegate { Application.Exit(); });
                tray.MouseClick += (sender, e) => { if (e.Button == MouseButtons.Left) Process.Start(Home); };
                timer.Tick += async delegate {
                    timer.Stop();
                    bool online = await Responding(client, Home);
                    if (!tray.Visible) return;
                    tray.Icon = online ? logo : SystemIcons.Warning;
                    tray.Text = status.Text = "LANStream Enhanced - " + (online ? "Running" : "Not responding");
                    timer.Interval = 10000;
                    timer.Start();
                };
                tray.Visible = true;
                timer.Start();
                Application.Run();
            }
        }
    }

    // Static files work before authentication and do not reset the server's idle timer.
    internal static async Task<bool> Responding(HttpClient client, string home)
    {
        try
        {
            // Older boot installations predate the tray icon but share this small script.
            byte[] data = await client.GetByteArrayAsync(home + "static/favorite.js");
            string script = System.Text.Encoding.UTF8.GetString(data);
            return script.Contains("X-LANStream-CSRF") && script.Contains("/api/favorites");
        }
        catch (HttpRequestException) { return false; }
        catch (OperationCanceledException) { return false; }
    }
}
