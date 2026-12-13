using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using LibreHardwareMonitor.Hardware;

namespace LhmHelper
{
    internal static class Program
    {
        private static readonly object LockObj = new object();
        private static Computer _comp;
        private static readonly HashSet<string> SeenFans = new HashSet<string>(StringComparer.Ordinal);
        private static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 1048576 };
        private static volatile bool _running = true;

        private static void Main(string[] args)
        {
            Console.InputEncoding = Encoding.UTF8;
            Console.OutputEncoding = Encoding.UTF8;

            string baseDir = AppDomain.CurrentDomain.BaseDirectory;
            string lhmDir = Path.Combine(baseDir, "LibreHardwareMonitor");
            AppDomain.CurrentDomain.AssemblyResolve += (sender, eventArgs) =>
            {
                try
                {
                    string shortName = new AssemblyName(eventArgs.Name).Name + ".dll";
                    string candidate = Path.Combine(lhmDir, shortName);
                    if (File.Exists(candidate))
                    {
                        return Assembly.LoadFrom(candidate);
                    }
                }
                catch { }
                return null;
            };

            if (!InitComputer())
            {
                Console.WriteLine("{\"type\":\"error\",\"error\":\"Computer.Open failed\"}");
                Console.Out.Flush();
                return;
            }

            // Stdin command reader thread
            var cmdThread = new Thread(ReadCommands) { IsBackground = true };
            cmdThread.Start();

            // Snapshot loop (~500ms)
            while (_running)
            {
                try
                {
                    Dictionary<string, object> snap;
                    lock (LockObj)
                    {
                        snap = ReadSnapshot();
                    }
                    snap["type"] = "snapshot";
                    string line = Json.Serialize(snap);
                    Console.WriteLine(line);
                    Console.Out.Flush();
                }
                catch (Exception ex)
                {
                    try
                    {
                        Console.WriteLine(Json.Serialize(new Dictionary<string, object>
                        {
                            { "type", "error" },
                            { "error", ex.Message }
                        }));
                        Console.Out.Flush();
                    }
                    catch { }
                }

                for (int i = 0; i < 10 && _running; i++)
                {
                    Thread.Sleep(50);
                }
            }

            lock (LockObj)
            {
                try { if (_comp != null) _comp.Close(); } catch { }
                _comp = null;
            }
        }

        private static bool InitComputer()
        {
            try
            {
                var comp = new Computer
                {
                    IsCpuEnabled = true,
                    IsGpuEnabled = true,
                    IsMotherboardEnabled = true,
                    IsMemoryEnabled = true
                };
                comp.Open();
                Thread.Sleep(1000);
                _comp = comp;
                return true;
            }
            catch
            {
                _comp = null;
                return false;
            }
        }

        private static void ReadCommands()
        {
            try
            {
                string line;
                while ((line = Console.ReadLine()) != null)
                {
                    line = line.Trim();
                    if (line.Length == 0) continue;
                    try
                    {
                        var cmdObj = Json.Deserialize<Dictionary<string, object>>(line);
                        if (cmdObj == null) continue;
                        string cmd = cmdObj.ContainsKey("cmd") ? Convert.ToString(cmdObj["cmd"]) : "";
                        if (cmd == "quit")
                        {
                            _running = false;
                            break;
                        }
                        if (cmd == "mark_seen" && cmdObj.ContainsKey("names"))
                        {
                            var arr = cmdObj["names"] as System.Collections.IEnumerable;
                            if (arr != null)
                            {
                                lock (LockObj)
                                {
                                    foreach (var item in arr)
                                    {
                                        string nm = Convert.ToString(item);
                                        if (!string.IsNullOrEmpty(nm)) SeenFans.Add(nm);
                                    }
                                }
                            }
                            continue;
                        }
                        if (cmd == "set_fan")
                        {
                            string name = cmdObj.ContainsKey("name") ? Convert.ToString(cmdObj["name"]) : "";
                            double pct = cmdObj.ContainsKey("pct") ? Convert.ToDouble(cmdObj["pct"], CultureInfo.InvariantCulture) : 50.0;
                            if (pct < 0.0) pct = 0.0;
                            if (pct > 100.0) pct = 100.0;
                            bool ok = false;
                            lock (LockObj)
                            {
                                if (!string.IsNullOrEmpty(name)) SeenFans.Add(name);
                                var ctrl = FindFanControl(name);
                                if (ctrl != null)
                                {
                                    ctrl.SetSoftware((float)pct);
                                    ok = true;
                                }
                            }
                            EmitAck(cmd, name, ok);
                        }
                        else if (cmd == "reset_fan")
                        {
                            string name = cmdObj.ContainsKey("name") ? Convert.ToString(cmdObj["name"]) : "";
                            bool ok = false;
                            lock (LockObj)
                            {
                                var ctrl = FindFanControl(name);
                                if (ctrl != null)
                                {
                                    ctrl.SetDefault();
                                    ok = true;
                                }
                            }
                            EmitAck(cmd, name, ok);
                        }
                    }
                    catch { }
                }
            }
            catch { }
            _running = false;
        }

        private static void EmitAck(string cmd, string name, bool ok)
        {
            try
            {
                Console.WriteLine(Json.Serialize(new Dictionary<string, object>
                {
                    { "type", "ack" },
                    { "cmd", cmd },
                    { "name", name },
                    { "ok", ok }
                }));
                Console.Out.Flush();
            }
            catch { }
        }

        private static IControl FindFanControl(string fanName)
        {
            if (_comp == null || string.IsNullOrEmpty(fanName)) return null;
            foreach (var hw in _comp.Hardware)
            {
                if (hw.HardwareType != HardwareType.Motherboard) continue;
                foreach (var s in hw.Sensors)
                {
                    if (s.SensorType == SensorType.Control && (s.Name ?? "") == fanName)
                        return s.Control;
                }
                foreach (var sub in hw.SubHardware)
                {
                    foreach (var s in sub.Sensors)
                    {
                        if (s.SensorType == SensorType.Control && (s.Name ?? "") == fanName)
                            return s.Control;
                    }
                }
            }
            return null;
        }

        private static Dictionary<string, object> ReadSnapshot()
        {
            foreach (var hw in _comp.Hardware)
            {
                hw.Update();
            }

            string cpuName = null;
            int? cpuFreq = null;
            double? cpuTemp = null;
            double? cpuPower = null;
            double? cpuUtil = null;

            string gpuName = null;
            int? gpuCoreMhz = null;
            int? gpuMemMhz = null;
            double? gpuTemp = null;
            double? gpuPower = null;
            double? gpuUtil = null;
            double? gpuFanPct = null;
            int? gpuFanRpm = null;

            var fans = new List<Dictionary<string, object>>();
            var dimms = new List<Dictionary<string, object>>();

            foreach (var hw in _comp.Hardware)
            {
                var sensors = new List<ISensor>(hw.Sensors);
                foreach (var sub in hw.SubHardware)
                {
                    sub.Update();
                    sensors.AddRange(sub.Sensors);
                }

                var ht = hw.HardwareType;
                if (ht == HardwareType.Cpu)
                {
                    cpuName = hw.Name;
                    double freqMax = 0.0;
                    foreach (var s in sensors)
                    {
                        string nm = s.Name ?? "";
                        if (s.SensorType == SensorType.Clock && (nm.StartsWith("P-Core") || nm.StartsWith("E-Core")))
                        {
                            if (s.Value.HasValue) freqMax = Math.Max(freqMax, s.Value.Value);
                        }
                        else if (s.SensorType == SensorType.Temperature && nm == "CPU Package")
                        {
                            if (s.Value.HasValue) cpuTemp = Math.Round(s.Value.Value, 1);
                        }
                        else if (s.SensorType == SensorType.Power && nm == "CPU Package")
                        {
                            if (s.Value.HasValue) cpuPower = Math.Round(s.Value.Value, 1);
                        }
                        else if (s.SensorType == SensorType.Load && nm == "CPU Total")
                        {
                            if (s.Value.HasValue) cpuUtil = Math.Round(s.Value.Value, 1);
                        }
                    }
                    if (freqMax > 0) cpuFreq = (int)Math.Round(freqMax);
                }
                else if (ht == HardwareType.GpuNvidia || ht == HardwareType.GpuAmd || ht == HardwareType.GpuIntel)
                {
                    gpuName = hw.Name;
                    foreach (var s in sensors)
                    {
                        string nm = s.Name ?? "";
                        if (s.SensorType == SensorType.Clock && nm.Contains("Core"))
                        {
                            if (s.Value.HasValue) gpuCoreMhz = (int)Math.Round(s.Value.Value);
                        }
                        else if (s.SensorType == SensorType.Clock && nm.Contains("Mem"))
                        {
                            if (s.Value.HasValue) gpuMemMhz = (int)Math.Round(s.Value.Value);
                        }
                        else if (s.SensorType == SensorType.Temperature && nm.Contains("Core"))
                        {
                            if (s.Value.HasValue) gpuTemp = Math.Round(s.Value.Value, 1);
                        }
                        else if (s.SensorType == SensorType.Power && nm.Contains("Package"))
                        {
                            if (s.Value.HasValue) gpuPower = Math.Round(s.Value.Value, 1);
                        }
                        else if (s.SensorType == SensorType.Load && nm.Contains("Core"))
                        {
                            if (s.Value.HasValue) gpuUtil = Math.Round(s.Value.Value, 1);
                        }
                        else if (s.SensorType == SensorType.Fan && nm.Contains("GPU"))
                        {
                            if (s.Value.HasValue)
                            {
                                int rpm = (int)Math.Round(s.Value.Value);
                                if (!gpuFanRpm.HasValue || rpm > gpuFanRpm.Value) gpuFanRpm = rpm;
                            }
                        }
                        else if (s.SensorType == SensorType.Control && nm.Contains("GPU"))
                        {
                            if (s.Value.HasValue)
                            {
                                double pct = Math.Round(s.Value.Value, 1);
                                if (!gpuFanPct.HasValue || pct > gpuFanPct.Value) gpuFanPct = pct;
                            }
                        }
                    }
                }
                else if (ht == HardwareType.Motherboard)
                {
                    var ctrlPcts = new Dictionary<string, double>(StringComparer.Ordinal);
                    foreach (var s in sensors)
                    {
                        if (s.SensorType == SensorType.Control && s.Value.HasValue)
                        {
                            ctrlPcts[s.Name ?? ""] = Math.Round(s.Value.Value, 1);
                        }
                    }
                    foreach (var s in sensors)
                    {
                        if (s.SensorType != SensorType.Fan || !s.Value.HasValue) continue;
                        string nm = s.Name ?? "";
                        double rpmF = s.Value.Value;
                        if (rpmF > 0) SeenFans.Add(nm);
                        if (rpmF > 0 || SeenFans.Contains(nm))
                        {
                            double pctVal;
                            object pctObj = ctrlPcts.TryGetValue(nm, out pctVal) ? (object)pctVal : null;
                            fans.Add(new Dictionary<string, object>
                            {
                                { "name", nm },
                                { "rpm", (int)Math.Round(rpmF) },
                                { "pct", pctObj }
                            });
                        }
                    }
                }
                else if (ht == HardwareType.Memory)
                {
                    string hname = hw.Name ?? "";
                    if (hname.StartsWith("Virtual") || hname.StartsWith("Total")) continue;
                    string slot = null;
                    double? temp = null;
                    double? cap = null;
                    foreach (var s in sensors)
                    {
                        if (!s.Value.HasValue) continue;
                        string nm = s.Name ?? "";
                        if (s.SensorType == SensorType.Temperature && nm.StartsWith("DIMM"))
                        {
                            int hashIdx = nm.LastIndexOf('#');
                            string suffix = hashIdx >= 0 ? nm.Substring(hashIdx + 1).Trim() : nm.Replace("DIMM", "").Trim();
                            slot = "DIMM " + suffix;
                            temp = Math.Round(s.Value.Value, 1);
                        }
                        else if (s.SensorType == SensorType.Data && nm == "Capacity")
                        {
                            cap = Math.Round(s.Value.Value, 1);
                        }
                    }
                    if (temp.HasValue)
                    {
                        dimms.Add(new Dictionary<string, object>
                        {
                            { "slot", slot ?? (hname.Length > 0 ? hname : "DIMM") },
                            { "temp", temp.Value },
                            { "capacity_gb", cap }
                        });
                    }
                }
            }

            fans.Sort((a, b) =>
            {
                string na = Convert.ToString(a["name"]).ToLowerInvariant();
                string nb = Convert.ToString(b["name"]).ToLowerInvariant();
                int ga = (na.Contains("cpu") && na.Contains("fan")) ? 0 : 1;
                int gb = (nb.Contains("cpu") && nb.Contains("fan")) ? 0 : 1;
                if (ga != gb) return ga.CompareTo(gb);
                return string.CompareOrdinal(na, nb);
            });

            dimms.Sort((a, b) =>
            {
                int ka = ParseDimmOrder(Convert.ToString(a["slot"]));
                int kb = ParseDimmOrder(Convert.ToString(b["slot"]));
                return ka.CompareTo(kb);
            });

            return new Dictionary<string, object>
            {
                { "cpu", new Dictionary<string, object> {
                    { "name", cpuName },
                    { "freq_mhz", cpuFreq },
                    { "temp", cpuTemp },
                    { "power", cpuPower },
                    { "util", cpuUtil }
                }},
                { "gpu", new Dictionary<string, object> {
                    { "name", gpuName },
                    { "core_mhz", gpuCoreMhz },
                    { "mem_mhz", gpuMemMhz },
                    { "temp", gpuTemp },
                    { "power", gpuPower },
                    { "util", gpuUtil },
                    { "fan_pct", gpuFanPct },
                    { "fan_rpm", gpuFanRpm }
                }},
                { "fans", fans },
                { "mem", new Dictionary<string, object> { { "dimms", dimms } } }
            };
        }

        private static int ParseDimmOrder(string slot)
        {
            if (string.IsNullOrEmpty(slot)) return 99;
            string[] parts = slot.Split(new[] { ' ' }, StringSplitOptions.RemoveEmptyEntries);
            int val;
            if (parts.Length > 0 && int.TryParse(parts[parts.Length - 1], out val)) return val;
            return 99;
        }
    }
}
