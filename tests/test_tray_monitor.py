"""Exercise the Windows monitor without installing it or touching Windows Startup."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == 'nt', 'Windows .NET Framework required')
class TrayMonitorTests(unittest.TestCase):
    def test_monitor_recognizes_lanstream_after_outage(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(503 if len(paths) == 1 else 200)
                self.end_headers()
                self.wfile.write(b'unrelated' if len(paths) == 2 else script)

            def log_message(self, *args):
                pass

        paths = []
        script = (ROOT / 'static/favorite.js').read_bytes()
        with tempfile.TemporaryDirectory() as work, HTTPServer(('127.0.0.1', 0), Handler) as server:
            probe = Path(work) / 'Probe.cs'
            probe.write_text("""
using System;
using System.Net.Http;
class Probe {
    static void Main(string[] args) {
        using (var client = new HttpClient(new HttpClientHandler { UseProxy = false })) {
            foreach (bool expected in new[] { false, false, true })
                if (LANStreamTray.Responding(client, args[0]).Result != expected)
                    throw new Exception("Wrong server status");
        }
    }
}
""")
            compiler = Path(os.environ['SystemRoot']) / 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
            subprocess.run([compiler, '/nologo', '/main:Probe', '/reference:System.Net.Http.dll',
                            probe, ROOT / 'scripts/LANStreamTray.cs'], cwd=work, check=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                subprocess.run([Path(work) / 'Probe.exe', f'http://127.0.0.1:{server.server_port}/'],
                               check=True, timeout=15)
            finally:
                server.shutdown()
                thread.join()
            self.assertEqual(paths, ['/static/favorite.js'] * 3)
