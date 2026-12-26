// Hitosi CDP 原生 Windows 静默启动器（支持热改源码、零黑框、独立图标与任务栏固定）。
// 编译方式：运行 tools\build_win_launcher.cmd（仅依赖 Windows 内置 .NET Framework csc.exe）。
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32;

[assembly: AssemblyTitle("Hitosi CDP")]
[assembly: AssemblyDescription("Hitosi CDP · GBF 一体化桌面助手启动器")]
[assembly: AssemblyProduct("Hitosi CDP")]
[assembly: AssemblyVersion("1.0.0.0")]
[assembly: AssemblyFileVersion("1.0.0.0")]

namespace HitosiCdpLauncher
{
    internal static class Program
    {
        private const string AppUserModelId = "Cezearu.HitosiCDP.App";

        [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
        private static extern int SetCurrentProcessExplicitAppUserModelID(string appID);

        [DllImport("user32.dll", CharSet = CharSet.Unicode)]
        private static extern int MessageBoxW(IntPtr hWnd, string text, string caption, uint type);

        private static void ShowError(string msg)
        {
            MessageBoxW(IntPtr.Zero, msg, "Hitosi CDP 启动失败", 0x10u);
        }

        private static bool IsWindowsAppsStub(string path)
        {
            return path.IndexOf("\\Microsoft\\WindowsApps\\", StringComparison.OrdinalIgnoreCase) >= 0;
        }

        private static string FindExecutableInPath(string exeName, bool skipWindowsApps)
        {
            string pathEnv = Environment.GetEnvironmentVariable("PATH") ?? "";
            foreach (string rawDir in pathEnv.Split(';'))
            {
                string dir = rawDir.Trim().Trim('"');
                if (string.IsNullOrEmpty(dir)) continue;
                try
                {
                    string candidate = Path.Combine(dir, exeName);
                    if (File.Exists(candidate))
                    {
                        if (skipWindowsApps && IsWindowsAppsStub(candidate)) continue;
                        return candidate;
                    }
                }
                catch { }
            }
            return null;
        }

        private static string FindFromRegistry()
        {
            var roots = new[] { Registry.CurrentUser, Registry.LocalMachine };
            var candidates = new List<string>();
            foreach (var root in roots)
            {
                try
                {
                    using (var key = root.OpenSubKey(@"SOFTWARE\Python\PythonCore"))
                    {
                        if (key == null) continue;
                        var versions = key.GetSubKeyNames();
                        Array.Sort(versions, StringComparer.OrdinalIgnoreCase);
                        Array.Reverse(versions);
                        foreach (string ver in versions)
                        {
                            using (var ip = key.OpenSubKey(ver + @"\InstallPath"))
                            {
                                if (ip == null) continue;
                                string installDir = ip.GetValue("") as string;
                                if (string.IsNullOrEmpty(installDir)) continue;
                                string pyw = Path.Combine(installDir, "pythonw.exe");
                                if (File.Exists(pyw)) candidates.Add(pyw);
                            }
                        }
                    }
                }
                catch { }
            }
            return candidates.Count > 0 ? candidates[0] : null;
        }

        private static string FindPythonW(string appDir)
        {
            // 1. 显式环境变量覆盖
            string envPy = Environment.GetEnvironmentVariable("HITOSI_PYTHONW");
            if (!string.IsNullOrEmpty(envPy) && File.Exists(envPy)) return envPy;

            // 2. 项目本地虚拟环境（若存在）
            string[] localVenvs = {
                Path.Combine(appDir, ".venv", "Scripts", "pythonw.exe"),
                Path.Combine(appDir, "venv", "Scripts", "pythonw.exe"),
            };
            foreach (string p in localVenvs)
            {
                if (File.Exists(p)) return p;
            }

            // 3. PATH 中的真实 pythonw.exe（优先跳过 WindowsApps 空壳）
            string fromPath = FindExecutableInPath("pythonw.exe", true);
            if (!string.IsNullOrEmpty(fromPath)) return fromPath;

            // 4. 注册表 PythonCore（按版本从高到低）
            string fromReg = FindFromRegistry();
            if (!string.IsNullOrEmpty(fromReg)) return fromReg;

            // 5. pyw.exe 启动器
            string pyw = FindExecutableInPath("pyw.exe", true);
            if (!string.IsNullOrEmpty(pyw)) return pyw;
            string winPyw = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows), "pyw.exe");
            if (File.Exists(winPyw)) return winPyw;

            // 6. 常见安装路径兜底
            string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string[] searchRoots = { @"C:\", Path.Combine(localApp, "Programs", "Python") };
            foreach (string sr in searchRoots)
            {
                if (!Directory.Exists(sr)) continue;
                try
                {
                    var dirs = Directory.GetDirectories(sr, "Python3*");
                    Array.Sort(dirs, StringComparer.OrdinalIgnoreCase);
                    Array.Reverse(dirs);
                    foreach (string d in dirs)
                    {
                        string cand = Path.Combine(d, "pythonw.exe");
                        if (File.Exists(cand)) return cand;
                    }
                }
                catch { }
            }

            return FindExecutableInPath("pythonw.exe", false);
        }

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            bool needQuotes = false;
            foreach (char c in arg)
            {
                if (char.IsWhiteSpace(c) || c == '"') { needQuotes = true; break; }
            }
            if (!needQuotes) return arg;
            var sb = new StringBuilder();
            sb.Append('"');
            int backslashes = 0;
            foreach (char c in arg)
            {
                if (c == '\\')
                {
                    backslashes++;
                }
                else if (c == '"')
                {
                    sb.Append('\\', backslashes * 2 + 1);
                    sb.Append('"');
                    backslashes = 0;
                }
                else
                {
                    if (backslashes > 0) { sb.Append('\\', backslashes); backslashes = 0; }
                    sb.Append(c);
                }
            }
            if (backslashes > 0) sb.Append('\\', backslashes * 2);
            sb.Append('"');
            return sb.ToString();
        }

        [STAThread]
        private static int Main(string[] args)
        {
            try { SetCurrentProcessExplicitAppUserModelID(AppUserModelId); } catch { }

            string exePath = Assembly.GetExecutingAssembly().Location;
            string appDir = Path.GetDirectoryName(exePath) ?? Environment.CurrentDirectory;
            string mainPy = Path.Combine(appDir, "main.py");
            if (!File.Exists(mainPy))
            {
                ShowError("未找到主程序入口文件：\n" + mainPy + "\n\n请确认 HitosiCDP.exe 位于 hitosi_cdp 根目录内。");
                return 1;
            }

            string pythonw = FindPythonW(appDir);
            if (string.IsNullOrEmpty(pythonw))
            {
                ShowError("未找到 pythonw.exe。\n\n请安装 Python 3 并加入 PATH，或设置环境变量 HITOSI_PYTHONW 指向 pythonw.exe。");
                return 1;
            }

            var argParts = new List<string> { QuoteArg(mainPy) };
            foreach (string a in args)
            {
                argParts.Add(QuoteArg(a));
            }

            try
            {
                var psi = new ProcessStartInfo
                {
                    FileName = pythonw,
                    Arguments = string.Join(" ", argParts.ToArray()),
                    WorkingDirectory = appDir,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                };
                Process.Start(psi);
                return 0;
            }
            catch (Exception ex)
            {
                ShowError("拉起 Python 失败：\n" + pythonw + "\n\n" + ex.Message);
                return 1;
            }
        }
    }
}
