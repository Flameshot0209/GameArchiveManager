// Single-file Standard setup. The reviewed compressed payload is appended
// after compilation; the exact length and digest are embedded in this stub.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Threading;
using System.Windows.Forms;

internal static class GamSetup
{
    private const long PayloadBytes = __GAM_SETUP_BYTES__L;
    private const string PayloadSha = "__GAM_SETUP_SHA__";
    private const long MaxExpanded = 3L * 1024 * 1024 * 1024 + 16L * 1024 * 1024;
    private static readonly HashSet<string> Top = new HashSet<string>(StringComparer.Ordinal) {
        "GAM.exe", "Launch-GAM.py", "portable-manifest.json" };

    private static void Ordinary(string path)
    {
        for (string node = path; node != null; node = Path.GetDirectoryName(node))
            if ((File.GetAttributes(node) & FileAttributes.ReparsePoint) != 0)
                throw new IOException("Setup cannot traverse linked paths.");
    }

    private static string CheckedMember(string name, bool directory)
    {
        if (directory) name = name.Substring(0, name.Length - 1);
        string[] parts = name.Split('/');
        if (directory)
        {
            if (parts[0] != "app" || (parts.Length > 1 && parts[1] != "site" && parts[1] != "python"))
                throw new InvalidDataException("Unexpected setup directory.");
        }
        else if (parts.Length == 1 ? !Top.Contains(name) :
            (parts.Length < 3 || parts[0] != "app" || (parts[1] != "site" && parts[1] != "python")))
            throw new InvalidDataException("Unexpected setup file.");
        foreach (string part in parts)
        {
            if (part.Length == 0 || part == "." || part == ".." ||
                part.EndsWith(".") || part.EndsWith(" ") ||
                part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0 || part.Contains("\\"))
                throw new InvalidDataException("Unsafe setup member.");
            string stem = part.Split('.')[0].ToUpperInvariant();
            if (stem == "CON" || stem == "NUL" || stem == "AUX" || stem == "PRN" ||
                (stem.Length == 4 && (stem.StartsWith("COM") || stem.StartsWith("LPT")) &&
                 stem[3] >= '1' && stem[3] <= '9'))
                throw new InvalidDataException("Reserved setup member.");
        }
        return String.Join(Path.DirectorySeparatorChar.ToString(), parts);
    }

    private static void CreateParents(string folder, string root, List<string> directories)
    {
        if (String.Equals(folder, root, StringComparison.OrdinalIgnoreCase))
        {
            Ordinary(root);
            return;
        }
        CreateParents(Path.GetDirectoryName(folder), root, directories);
        if (!Directory.Exists(folder))
        {
            Directory.CreateDirectory(folder);
            directories.Add(folder);
        }
        Ordinary(folder);
    }

    private static void Extract(string staging, List<string> files, List<string> directories,
                                Action<string, int> progress)
    {
        string zipPath = Path.Combine(staging, "payload.zip");
        using (FileStream source = new FileStream(Application.ExecutablePath, FileMode.Open, FileAccess.Read, FileShare.Read))
        {
            if (PayloadBytes <= 0 || PayloadBytes > MaxExpanded || source.Length <= PayloadBytes)
                throw new InvalidDataException("Invalid setup payload length.");
            source.Seek(-PayloadBytes, SeekOrigin.End);
            using (FileStream zip = new FileStream(zipPath, FileMode.CreateNew, FileAccess.ReadWrite, FileShare.None))
            using (SHA256 digest = SHA256.Create())
            {
                files.Add(zipPath);
                byte[] buffer = new byte[1024 * 1024];
                long done = 0;
                int last = -1;
                while (done < PayloadBytes)
                {
                    int count = source.Read(buffer, 0, (int)Math.Min(buffer.Length, PayloadBytes - done));
                    if (count == 0) throw new EndOfStreamException();
                    zip.Write(buffer, 0, count);
                    digest.TransformBlock(buffer, 0, count, buffer, 0);
                    done += count;
                    int percent = (int)(done * 100 / PayloadBytes);
                    if (percent != last) { progress("Verifying installer payload...", percent); last = percent; }
                }
                digest.TransformFinalBlock(new byte[0], 0, 0);
                string actual = BitConverter.ToString(digest.Hash).Replace("-", "").ToLowerInvariant();
                if (!String.Equals(actual, PayloadSha, StringComparison.Ordinal))
                    throw new InvalidDataException("Installer payload failed its integrity check.");
                zip.Flush(true);
                zip.Position = 0;
                using (ZipArchive archive = new ZipArchive(zip, ZipArchiveMode.Read, true))
                {
                    if (archive.Entries.Count == 0 || archive.Entries.Count > 100010)
                        throw new InvalidDataException("Invalid setup member count.");
                    long expanded = 0;
                    var members = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                    foreach (ZipArchiveEntry entry in archive.Entries)
                    {
                        bool directory = entry.FullName.EndsWith("/");
                        string relative = CheckedMember(entry.FullName, directory);
                        if (!members.Add(relative.Replace(Path.DirectorySeparatorChar, '/')) ||
                            (directory && entry.Length != 0) || entry.Length < 0 || entry.Length > 1024L * 1024 * 1024 ||
                            entry.Length > MaxExpanded - expanded)
                            throw new InvalidDataException("Duplicate or oversized setup content.");
                        expanded += entry.Length;
                    }
                    foreach (string required in Top)
                        if (!members.Contains(required)) throw new InvalidDataException("Incomplete setup content.");
                    if (!members.Contains("app/python/python.exe")) throw new InvalidDataException("Missing embedded interpreter.");
                    long written = 0;
                    last = -1;
                    foreach (ZipArchiveEntry entry in archive.Entries)
                    {
                        bool directory = entry.FullName.EndsWith("/");
                        string path = Path.GetFullPath(Path.Combine(staging, CheckedMember(entry.FullName, directory)));
                        if (!path.StartsWith(staging + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                            throw new InvalidDataException("Setup member escaped staging.");
                        if (directory)
                        {
                            CreateParents(path, staging, directories);
                            continue;
                        }
                        CreateParents(Path.GetDirectoryName(path), staging, directories);
                        using (Stream input = entry.Open())
                        using (FileStream output = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None))
                        {
                            files.Add(path);
                            long memberBytes = 0;
                            int count;
                            while ((count = input.Read(buffer, 0, buffer.Length)) > 0)
                            {
                                if (count > entry.Length - memberBytes)
                                    throw new InvalidDataException("Setup member exceeded its declared length.");
                                output.Write(buffer, 0, count);
                                memberBytes += count;
                                written += count;
                                int percent = expanded == 0 ? 100 : (int)(written * 100 / expanded);
                                if (percent != last) { progress("Preparing installation files...", percent); last = percent; }
                            }
                            if (memberBytes != entry.Length) throw new InvalidDataException("Truncated setup member.");
                        }
                    }
                }
            }
        }
    }

    private static void Cleanup(string staging, List<string> files, List<string> directories)
    {
        // Never recursively delete an unknown directory, including one planted
        // by another process. Only our exact created paths are eligible.
        string lease = Path.Combine(staging, "GAM-use.lock");
        try
        {
            if (File.Exists(lease))
            {
                Ordinary(lease);
                if (new FileInfo(lease).Length <= 1) files.Add(lease);
            }
        } catch (IOException) {} catch (UnauthorizedAccessException) {}
        for (int i = files.Count - 1; i >= 0; --i)
            try { Ordinary(files[i]); File.Delete(files[i]); }
            catch (IOException) {} catch (UnauthorizedAccessException) {}
        for (int i = directories.Count - 1; i >= 0; --i)
            try { Ordinary(directories[i]); Directory.Delete(directories[i], false); }
            catch (IOException) {} catch (UnauthorizedAccessException) {}
    }

    private static int Run(bool verifyOnly, Action<string, int> progress, Action hide)
    {
        string parent = Path.GetFullPath(Path.GetTempPath());
        Ordinary(parent);
        string staging = Path.Combine(parent, "GAM-setup-" + Guid.NewGuid().ToString("N"));
        if (Directory.Exists(staging) || File.Exists(staging)) throw new IOException("Temporary setup path already exists.");
        Directory.CreateDirectory(staging);
        var files = new List<string>();
        var directories = new List<string> { staging };
        try
        {
            Extract(staging, files, directories, progress);
            if (verifyOnly) return 0;
            hide();
            string launcher = Path.Combine(staging, "GAM.exe");
            Ordinary(launcher);
            using (Process child = Process.Start(new ProcessStartInfo(launcher, "--install") {
                WorkingDirectory = staging, UseShellExecute = false }))
            {
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        finally { Cleanup(staging, files, directories); }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length == 1 && args[0] == "--verify-only")
        {
            try { return Run(true, (message, percent) => {}, () => {}); }
            catch { return 1; }
        }
        if (args.Length != 0) return 2;
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        using (Form form = new Form())
        {
            form.Text = "Game Archive Manager Setup";
            form.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            form.StartPosition = FormStartPosition.CenterScreen;
            form.FormBorderStyle = FormBorderStyle.FixedDialog;
            form.ControlBox = false;
            form.ClientSize = new Size(480, 112);
            form.BackColor = Color.FromArgb(25, 30, 37);
            Label label = new Label { Location = new Point(20, 18), Size = new Size(440, 34),
                ForeColor = Color.White, Text = "Preparing Game Archive Manager Setup..." };
            ProgressBar progress = new ProgressBar { Location = new Point(20, 70), Size = new Size(440, 20) };
            form.Controls.AddRange(new Control[] { label, progress });
            int result = 1;
            bool finished = false;
            form.FormClosing += (sender, e) => { if (!finished) e.Cancel = true; };
            form.Shown += (sender, e) => {
                Thread worker = new Thread(() => {
                    string failure = null;
                    try
                    {
                        result = Run(false, (message, percent) =>
                            form.BeginInvoke(new Action(() => { label.Text = message; progress.Value = percent; })),
                            () => form.Invoke(new Action(form.Hide)));
                    }
                    catch (Exception ex) { failure = ex.Message; }
                    form.BeginInvoke(new Action(() => {
                        finished = true;
                        if (failure != null) MessageBox.Show(failure, form.Text, MessageBoxButtons.OK, MessageBoxIcon.Error);
                        form.Close();
                    }));
                });
                worker.Start();
            };
            Application.Run(form);
            return result;
        }
    }
}
