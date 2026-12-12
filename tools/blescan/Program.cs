// Windows BLE capture tool, used to characterise how a collar advertises (see docs/tractive-collar-ble.md).
//
//   blescan scan <seconds> [active|passive] [--watch MAC,MAC] [--out DIR] [--tag NAME]
//       Streams every advert to <out>/ble_<tag>_<stamp>.csv (flushed every second), prints watched-device adverts
//       live, and prints a summary of watched / collar-like devices at the end.
//
//   blescan gatt <MAC> [--hold SECONDS]
//       Connects (read-only), lists every service/characteristic, reads every readable characteristic,
//       holds the connection for --hold seconds (default 30), then disconnects. Never writes anything.
using System.Collections.Concurrent;
using System.Runtime.InteropServices.WindowsRuntime;
using System.Text;
using System.Text.RegularExpressions;
using Windows.Devices.Bluetooth;
using Windows.Devices.Bluetooth.Advertisement;
using Windows.Devices.Bluetooth.GenericAttributeProfile;

var argv = args.ToList();
string Opt(string name, string def)
{
    int i = argv.IndexOf(name);
    if (i < 0 || i + 1 >= argv.Count) return def;
    var v = argv[i + 1]; argv.RemoveRange(i, 2); return v;
}
string outDir = Opt("--out", DefaultCaptureDir());
string tag = Opt("--tag", "capture");
var watch = new HashSet<string>(Opt("--watch", "").ToUpperInvariant().Split(',', StringSplitOptions.RemoveEmptyEntries));
int hold = int.Parse(Opt("--hold", "30"));
bool coded = argv.Remove("--coded");
string mode = argv.Count > 0 ? argv[0] : "scan";

if (mode == "gatt") { await Gatt(argv[1], hold); return; }

int seconds = argv.Count > 1 ? int.Parse(argv[1]) : 60;
bool active = argv.Count <= 2 || argv[2] != "passive";
await Scan(seconds, active);

// ---------------------------------------------------------------------------------------------------------------

async Task Scan(int seconds, bool active)
{
    string[] collarUuidPrefixes = { "0000fe59", "20130001", "fd230001", "6e400001" };
    var q = new ConcurrentQueue<Row>();
    var all = new List<Row>();
    var w = new BluetoothLEAdvertisementWatcher
    {
        ScanningMode = active ? BluetoothLEScanningMode.Active : BluetoothLEScanningMode.Passive,
        AllowExtendedAdvertisements = true,
    };
    w.SignalStrengthFilter.SamplingInterval = TimeSpan.Zero;
    if (coded) Console.WriteLine($"Coded PHY scan: {EnableCodedPhy(w)}");
    w.Received += (_, a) =>
    {
        var adv = a.Advertisement;
        q.Enqueue(new Row(
            a.Timestamp.ToUnixTimeMilliseconds(), Mac(a.BluetoothAddress), a.BluetoothAddressType.ToString(),
            a.AdvertisementType.ToString(), a.IsConnectable, a.IsScanResponse, a.RawSignalStrengthInDBm,
            a.TransmitPowerLevelInDBm, adv.LocalName ?? "",
            string.Join(" ", adv.ServiceUuids.Select(u => u.ToString())),
            string.Join(" ", adv.ManufacturerData.Select(m => $"{m.CompanyId:X4}:{Hex(m.Data)}")),
            string.Join(" ", adv.DataSections.Select(s => $"{s.DataType:X2}={Hex(s.Data)}"))));
    };
    w.Stopped += (_, a) => Console.WriteLine($"Watcher stopped: {a.Error}");

    Directory.CreateDirectory(outDir);
    var csv = Path.GetFullPath(Path.Combine(outDir, $"ble_{tag}_{DateTime.Now:yyyyMMdd_HHmmss}.csv"));
    using var fw = new StreamWriter(csv) { AutoFlush = false };
    fw.WriteLine("t_ms,mac,addr_type,adv_type,connectable,scan_resp,rssi,tx_power,name,uuids,mfg,sections");
    Console.WriteLine($"Scanning ({(active ? "active" : "passive")}) for {seconds}s -> {csv}");
    w.Start();
    var end = DateTime.UtcNow.AddSeconds(seconds);
    while (DateTime.UtcNow < end)
    {
        await Task.Delay(1000);
        while (q.TryDequeue(out var r))
        {
            all.Add(r);
            fw.WriteLine($"{r.T},{r.Mac},{r.AddrType},{r.AdvType},{r.Connectable},{r.ScanResp},{r.Rssi},{r.Tx},\"{r.Name}\",\"{r.Uuids}\",\"{r.Mfg}\",\"{r.Sections}\"");
            if (watch.Contains(r.Mac))
                Console.WriteLine($"{DateTimeOffset.FromUnixTimeMilliseconds(r.T).ToLocalTime():HH:mm:ss.fff} {r.Mac} {r.AdvType,-22} rssi={r.Rssi} name={r.Name} {r.Sections}");
        }
        fw.Flush();
    }
    w.Stop();
    await Task.Delay(300);
    while (q.TryDequeue(out var r)) all.Add(r);
    Console.WriteLine($"Captured {all.Count} adverts from {all.Select(r => r.Mac).Distinct().Count()} addresses -> {csv}");

    foreach (var g in all.GroupBy(r => r.Mac))
    {
        var names = g.Select(r => r.Name).Where(n => n != "").Distinct().ToList();
        var uuids = g.SelectMany(r => r.Uuids.Split(' ', StringSplitOptions.RemoveEmptyEntries)).Distinct().ToList();
        bool watched = watch.Contains(g.Key);
        bool collarLike = names.Any(n => Regex.IsMatch(n, "^[A-Z0-9]{8}$")) || uuids.Any(u => collarUuidPrefixes.Any(p => u.StartsWith(p)));
        if (!watched && !collarLike) continue;
        var adv = g.Where(r => !r.ScanResp).OrderBy(r => r.T).ToList();
        var gaps = adv.Zip(adv.Skip(1), (x, y) => y.T - x.T).OrderBy(x => x).ToList();
        Console.WriteLine();
        Console.WriteLine($"=== {g.Key} {(watched ? "[WATCHED] " : "")}{string.Join(",", names)}");
        Console.WriteLine($"  adverts={g.Count()} (non-scan-resp {adv.Count}), rate={adv.Count / (double)seconds:F2}/s");
        if (gaps.Count > 0)
            Console.WriteLine($"  gap ms: min={gaps[0]} p10={gaps[gaps.Count / 10]} median={gaps[gaps.Count / 2]} p90={gaps[gaps.Count * 9 / 10]} max={gaps[^1]}");
        Console.WriteLine($"  rssi min/avg/max = {g.Min(r => r.Rssi)}/{g.Average(r => r.Rssi):F1}/{g.Max(r => r.Rssi)}");
        Console.WriteLine($"  addr types: {string.Join(",", g.Select(r => r.AddrType).Distinct())}  adv types: {string.Join(",", g.Select(r => r.AdvType).Distinct())}");
        Console.WriteLine($"  uuids: {string.Join(" | ", uuids)}");
        foreach (var s in g.Select(r => $"[{r.AdvType}] {r.Sections}").Distinct().Take(15)) Console.WriteLine($"    {s}");
    }
}

async Task Gatt(string macStr, int holdSeconds)
{
    ulong addr = Convert.ToUInt64(macStr.Replace(":", ""), 16);
    var t0 = DateTime.Now;
    void Log(string s) => Console.WriteLine($"{DateTime.Now:HH:mm:ss.fff} {s}");
    Log($"Connecting to {macStr} (random)...");
    using var dev = await BluetoothLEDevice.FromBluetoothAddressAsync(addr, BluetoothAddressType.Random);
    if (dev == null) { Log("Device not found"); return; }
    dev.ConnectionStatusChanged += (d, _) => Log($"ConnectionStatus -> {d.ConnectionStatus}");
    using var session = await GattSession.FromDeviceIdAsync(dev.BluetoothDeviceId);
    session.MaintainConnection = true;
    Log($"Name='{dev.Name}' DeviceId={dev.DeviceId}");

    var svcs = await dev.GetGattServicesAsync(BluetoothCacheMode.Uncached);
    Log($"GetGattServices: {svcs.Status}, {svcs.Services.Count} services. Connection={dev.ConnectionStatus}");
    foreach (var s in svcs.Services)
    {
        Console.WriteLine($"Service {s.Uuid}");
        var chars = await s.GetCharacteristicsAsync(BluetoothCacheMode.Uncached);
        foreach (var c in chars.Characteristics)
        {
            var line = $"  Char {c.Uuid} props=[{c.CharacteristicProperties}]";
            if (c.CharacteristicProperties.HasFlag(GattCharacteristicProperties.Read))
            {
                var r = await c.ReadValueAsync(BluetoothCacheMode.Uncached);
                if (r.Status == GattCommunicationStatus.Success)
                {
                    var b = r.Value.ToArray();
                    var ascii = new string(b.Select(x => x >= 32 && x < 127 ? (char)x : '.').ToArray());
                    line += $"\n      = {Convert.ToHexString(b)}  \"{ascii}\"";
                }
                else line += $"\n      read failed: {r.Status} {r.ProtocolError}";
            }
            var descs = await c.GetDescriptorsAsync(BluetoothCacheMode.Uncached);
            foreach (var d in descs.Descriptors) line += $"\n      desc {d.Uuid}";
            Console.WriteLine(line);
        }
        s.Dispose();
    }
    Log($"Holding connection for {holdSeconds}s...");
    for (int i = 0; i < holdSeconds; i++) await Task.Delay(1000);
    Log($"Releasing connection (status {dev.ConnectionStatus})");
    session.MaintainConnection = false;
}

// Turn on LE Coded PHY (long range) scanning alongside 1M. IBluetoothLEAdvertisementWatcher3 exists in Windows 11
// 24H2+ but not in the cached 22621 .NET projection, so call the ABI directly. IID and vtable slots come from the
// 10.0.26100 Windows.winmd: [6]get_UseUncoded1MPhy [7]put_UseUncoded1MPhy [8]get_UseCodedPhy [9]put_UseCodedPhy.
static unsafe string EnableCodedPhy(BluetoothLEAdvertisementWatcher w)
{
    var iid = new Guid("14d980be-4002-5dbe-8519-ffca6ca389f0");
    IntPtr unk = ((WinRT.IWinRTObject)w).NativeObject.ThisPtr;
    int hr = System.Runtime.InteropServices.Marshal.QueryInterface(unk, in iid, out IntPtr p3);
    if (hr < 0) return $"QueryInterface failed 0x{hr:X8} (OS too old?)";
    try
    {
        void** vtbl = *(void***)p3;
        int hr1 = ((delegate* unmanaged[Stdcall]<IntPtr, byte, int>)vtbl[7])(p3, 1);
        int hr2 = ((delegate* unmanaged[Stdcall]<IntPtr, byte, int>)vtbl[9])(p3, 1);
        byte u1, cp;
        ((delegate* unmanaged[Stdcall]<IntPtr, byte*, int>)vtbl[6])(p3, &u1);
        ((delegate* unmanaged[Stdcall]<IntPtr, byte*, int>)vtbl[8])(p3, &cp);
        return $"put1M=0x{hr1:X8} putCoded=0x{hr2:X8} -> Uncoded1M={u1} Coded={cp}";
    }
    finally { System.Runtime.InteropServices.Marshal.Release(p3); }
}

static string Mac(ulong a) => string.Join(":", Enumerable.Range(0, 6).Select(i => ((a >> (8 * (5 - i))) & 0xFF).ToString("X2")));
static string Hex(Windows.Storage.Streams.IBuffer? b) => b == null || b.Length == 0 ? "" : Convert.ToHexString(b.ToArray());
static string DefaultCaptureDir()
{
    // Walk up from the exe to find the repo's tools/ folder; captures go in tools/captures.
    var d = new DirectoryInfo(AppContext.BaseDirectory);
    while (d != null && !(d.Name == "tools" && Directory.Exists(Path.Combine(d.FullName, "blescan")))) d = d.Parent;
    return d != null ? Path.Combine(d.FullName, "captures") : Path.Combine(Environment.CurrentDirectory, "captures");
}

record Row(long T, string Mac, string AddrType, string AdvType, bool Connectable, bool ScanResp, short Rssi, short? Tx,
           string Name, string Uuids, string Mfg, string Sections);
