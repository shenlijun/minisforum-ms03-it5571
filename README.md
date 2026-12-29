# Minisforum MS-03 · IT5571

[下载最新版 DEB 和校验文件](https://github.com/shenlijun/minisforum-ms03-it5571/releases/latest) · [构建与测试](https://github.com/shenlijun/minisforum-ms03-it5571/actions)

一个 amd64 DEB 安装 MS-03 专用 DKMS 驱动、lm-sensors 检测工具、采集服务和中文 Web 面板。支持 Proxmox VE 和 Debian 宿主机。风扇由 BIOS 调速，驱动没有 PWM、强制匹配或调试寄存器接口。

![MS-03 硬件监控面板明暗主题切换，展示开机时长、CPU、内存、ZFS ARC、温度、风扇和硬盘 I/O](docs/dashboard.gif)

*动图展示 v0.1.1-16 的默认面板，每 3 秒切换一次浅色和深色主题。主机名、硬盘信息和监控读数均为模拟数据。CPU 核心、ZFS ARC 和硬盘详情默认收起。*

> **风扇通道**　「CPU信息」中的「风扇」为 TACH1（fan1），「SSD 风扇」为 TACH3（fan3）。TACH2（fan2）与 PCIe 风扇的对应关系尚未确认，面板不显示该通道。驱动、命令行和采集接口仍保留三路读数。

## 安装

在 MS-03 **宿主机** 的 root 终端操作。先用以下命令核对三行 DMI 值。驱动和安装脚本都要求厂商、产品和主板精确匹配。

```bash
cat /sys/class/dmi/id/{sys_vendor,product_name,board_name}
# Micro Computer (HK) Tech Limited
# MS-03
# PTWSA
```

**从旧版迁移**　APT 会提示移除独立的 `minisforum-it5571-dkms`、`minisforum-n5-it5571-dkms` 或 `minisforum-monitor`。请核实移除列表，备份自定义的 `/etc/default/minisforum-monitor`。新包沿用监控服务名和配置路径，内核模块改名为 `ms03_it5571`。如有手工安装的旧驱动或第三方风扇控制程序，请先按其文档退出并确认 BIOS 已接管。安装包只尝试卸载带有 MS-03 参数的旧 `minisforum_it5571` 模块。

请在下载目录执行以下命令。校验文件用于核对完整性，安装只需要一个 DEB。APT 需要能访问已配置的软件源以补齐系统依赖。

```bash
deb=minisforum-ms03-it5571_0.1.1-16_amd64.deb
sha256sum -c "$deb.sha256" &&
apt update &&
apt install "./$deb"
```

若宿主机运行旧内核、非默认内核或刚更新内核还没重启，可把最后一条安装命令替换为以下对应命令，同时明确指定正在运行的内核头文件。

```bash
# Proxmox VE
apt install "proxmox-headers-$(uname -r)" "./$deb"

# Debian
apt install "linux-headers-$(uname -r)" "./$deb"
```

APT 安装 DKMS、编译工具、默认内核头文件、lm-sensors、smartmontools、Python 3 和 iproute2 等依赖。安装程序为具备头文件的内核编译驱动，尝试加载当前内核模块和 coretemp，执行传感器检测，然后在首次安装时启用并启动监控。后续内核安装由 DKMS 自动重建，启动时按 DMI 别名加载。升级时尊重已停止的 Web 服务。

**从 0.1.0 系列升级**　直接安装新版 DEB 即可。DKMS 驱动升级到 `0.1.1`，不再注册或采集四路 IT5571 EC 温度。若旧模块正忙而无法卸载，检测工具会跳过旧模块的温度读取并提示重启。请在维护窗口重启宿主机以启用新模块。曾手动配置的 `ms03_ec_temps` 选项已失效，可从自定义 modprobe 配置中移除。

## 查看监控

浏览器标签页和面板左上角使用湖蓝色镂空芯片图标。标签页标题显示为 `主机名 · 硬件监控`，例如 `pve01 · 硬件监控`。主机名取自宿主机系统，用 IP 地址或域名访问时显示相同。修改主机名后，已打开的页面会在收到新采样时更新标题。

面板左上角的设备信息显示为 `主机名 / MS-03 / CPU 型号`。采集服务启动时从宿主机的 `/proc/cpuinfo` 读取 `model name`。面板显示时去掉型号中的 `(R)`、`(TM)` 和多余空格。如果读取不到型号，面板只显示主机名和机型。`GET /api/status` 的 `cpu_model` 字段保留原始型号，`board` 字段保留主板名称。

在可信管理网络中访问 **`http://宿主机内网IPv4:9571/`**。以下命令可查看实际监听地址和后台状态。

```bash
ss -ltn 'sport = :9571'
systemctl status minisforum-monitor.service minisforum-monitor-collector.service --no-pager
journalctl -u minisforum-monitor.service -b -n 15 --no-pager
```

默认 `LAN_IP=auto`，优先选择最低 metric 默认路由上的唯一私有 IPv4。多网卡无法自动选择时，在 `/etc/default/minisforum-monitor` 将 `LAN_IP` 的值改为本机管理网卡已分配的私有 IPv4 地址，然后执行 `systemctl restart minisforum-monitor.service`。不会回退到监听所有网卡。

网页和 `GET /api/status` 提供只读数据，**可访问面板的客户端也能读取完整硬盘序列号和 PCIe 路径**。HTTP 无密码、无 TLS，仅绑定一个 RFC 1918 地址，允许私网和本机回环来源。请用防火墙限制到可信管理网段，避免公网转发。Web 进程使用动态用户，无设备访问权限。独立采集服务在本地读取硬件，快照仅保存在 /run。

| 监测内容 | 读取方式 |
| --- | --- |
| 开机时长 | 页眉显示宿主机已运行的天、小时和分钟，每 5 秒随采样刷新。悬停可查看服务器本地开机日期、时间和时区偏移。 |
| CPU 使用率 | 对比相邻两次 `/proc/stat` 的整机 CPU 计数，扣除空闲和 I/O 等待时间，虚拟机运行时间只计一次。首次采样或在线 CPU 变化后，等待下一次采样。 |
| CPU 实时频率 | 显示采样时各逻辑 CPU 的平均频率及最低、最高值（GHz）。优先读取 sysfs 的 `cpuinfo_cur_freq`，再读 `scaling_cur_freq`，缺失时按编号从 `/proc/cpuinfo` 补齐。仅统计有有效读数的 CPU，数值取决于驱动上报。 |
| 内存占用 | 从 `/proc/meminfo` 读取 `MemTotal` 和 `MemAvailable`，两者之差为已用内存。显示总计、已用、ZFS ARC、可用和占用率，不含交换空间。 |
| 风扇转速 | PMC2 端口 0x68 和 0x6c，仅发送读转速命令。高低字节交叉校验，0 RPM 与读取失败分开显示。 |
| 温度 | 从 acpitz、coretemp 等系统 hwmon 设备读取温度。IT5571 仅用于风扇转速。 |
| 变化趋势 | 每 5 秒采样，保留最近 120 个点。重启采集服务后重新积累。 |
| 硬盘信息 | 每 5 秒采集磁盘 I/O，每隔约 5 分钟读取直连 ATA、NVMe、SCSI 设备的 SMART 信息，不发起自检。 |

### 系统信息

开机时长取自 `/proc/uptime` 第一列，开机时间取自 `/proc/stat` 的 `btime`。若其中一项暂时不可用，采集器会结合服务器采样时间和另一项计算。两项都不可用时隐藏时长。重启监控服务或刷新浏览器不会重置开机时长。`GET /api/status` 的顶层字段 `uptime_seconds` 为已运行的整秒数，`boot_time_local` 为服务器本地开机时间。

鼠标进入卡片时，当前卡片的底色高亮。深浅两种主题下，卡片边框均保持原色。展开核心详情后，各核心卡片独立高亮。

桌面端第一行左侧为「CPU信息」，右侧为「内存占用」。两张卡片等高，窗口宽度小于 880 像素时改为上下排列。

「占用」「频率」「温度」「风扇」分别对应 CPU 使用率、整机平均频率、CPU Package 温度和 CPU 风扇转速。四条曲线共用时间轴。每项指标按自己的固定范围显示，鼠标悬停可查看同一采样时刻的四个读数。CPU 使用率需要两次采样才能计算。启动时，CPU 占用趋势形成后，四条曲线和悬停提示一起跳过起始的空值，从首个有效占用读数开始。后续缺测处留空，缺失的当前读数显示为“—”。

文字说明、曲线和 ARC 占用色段共用随明暗主题切换的毛玻璃提示框。文字提示保留原文和换行，按窗口宽度自动折行。图表的多项读数仍按列对齐。按 Esc 可关闭提示。浏览器不支持背景模糊或启用减少透明度设置时，提示框使用纯色背景。

将鼠标移到图表上可查看采样点的读数。多条曲线共用一个提示框，每项占一行，项目名左端、冒号和读数起点分别上下对齐。较短的项目名按需分散字距，I/O 和 IOPS 保持连写。内存提示框用「ZFS」表示 ZFS ARC，图例和详情沿用完整名称。ACPI 温度、SSD 风扇等单条曲线只显示读数和单位。

第二行左侧为 ACPI 温度，右侧为 SSD 风扇。若系统还提供其他温度传感器，将在下一行显示。

`GET /api/status` 中的 `resources` 包含 `cpu`、`frequency` 和 `memory`，频率以 MHz 返回，内存容量以字节返回。`minisforum-monitor once` 会单独间隔至少 250 毫秒采样两次以计算 CPU 使用率和磁盘 I/O 速率。

### 内存分布与 ZFS ARC

内存卡片与 CPU 卡片使用相同的四列布局。半透明面积图显示最近 10 分钟的内存变化，整张图的高度代表当时的总计。绿色曲线表示已用内存，蓝色曲线表示其中的 ZFS ARC。绿线上方的底色表示可用内存。悬停可查看同一采样时刻的四个读数。

| 读数 | 计算方式 | 当前值所在的 API 字段 |
| --- | --- | --- |
| 总计 | MemTotal | `memory.total_bytes` |
| 已用 | MemTotal − MemAvailable，含 ARC | `memory.used_bytes` |
| ZFS ARC | OpenZFS 当前大小，只在已用区域内着色 | `arc.counters_bytes.size` |
| 可用 | MemAvailable，包含内核估计可回收的部分 | `memory.available_bytes` |

内存和 ARC 的 GB、MB 沿用二进制换算，分别等于 2³⁰ 和 2²⁰ 字节。面积和占用率均按原始字节数计算。总计、已用、可用以同一单位保留两位小数时，按余数分配末位，保证显示的已用与可用相加等于总计。悬停各图例可查看原始字节数。缺少总计或可用时，图中该处留空。ARC 缺测时只绘制已用曲线。若 ARC 超过已用，保留原始读数，暂停绘制该点的 ARC 层。

内存卡片中的 ZFS ARC 占比按宿主机总内存计算。点击「查看详情」展开「ZFS ARC 详情」，点击「收起详情」即可折叠。左侧按四列两行显示数据缓存、元数据缓存、ARC 头部、L2ARC 头部、Dbuf、Dnode、Bonus 缓冲和 ABD 对齐损耗。右侧依次显示当前大小 `size`、下限 `c_min`、目标 `c` 和上限 `c_max`。下方分段条的全长代表 ARC 上限，八个色段与左侧图例对应，剩余底色表示距上限的差额。窄屏下两侧内容上下排列。

各色段宽度按分项字节数除以上限计算，填充不透明度为 50%。指向任一色段时，该段的不透明度在深色主题下提高到 100%，浅色主题下提高到 85%。指向剩余空间时会高亮「距上限」区域。鼠标移入色段时，提示框与趋势图使用相同的字体、底色和明暗主题，移到「距上限」时只显示剩余容量。悬停色段或图例时，占比按分项字节数除以当前 ARC 大小计算。例如，当前 ARC 为 16 GB、数据缓存为 10 GB 时，提示框显示「数据缓存：10.000GB，占比62.50%」。零值保留读数，色段宽度为零。若上限无效、采样不完整、分项合计与当前大小有差异或当前大小超过上限，面板显示提示并保留有效读数，下一次采样时再检查。Slab、页表、ZFS ABD 和 vmalloc 仅供对照，不重复计入色条。

采集器每 5 秒读取 `/proc/meminfo` 和可用的 OpenZFS 计数，按每 kB 1024 字节换算。采样前后读取 `/proc/spl/kstat/zfs/abdstats`，用系统页大小乘以各阶分配块数与 2 的对应次幂的乘积之和。前后计数需要一致，并核对 OpenZFS 2.4.4 特殊零页产生的一页差额以及 ARC 报告的对齐损耗。读数变化或校验失败时最多采样三次。ABD 校验失败仅影响 ARC 详情，不会额外扣减或改写 ARC。

`/api/status` 的 `resources.memory.total_trend_bytes` 和 `available_trend_bytes` 分别保存总计和可用的字节历史，与 `resources.arc.trend` 按采样点对应。缺测记作 null。保留原有 `resources.memory.trend` 占用率和 `breakdown`、`breakdown_trend` 六项诊断数据，供已有客户端使用。`resources.memory.details` 提供可用的缓冲、页缓存和内核对照读数。`resources.arc.counters_bytes` 为原始 ARC 计数，`trend` 为大小历史。`size_minus_eight_parts_bytes` 和 `size_minus_data_meta_and_waste_bytes` 分别表示当前大小减八项之和，以及 size − data_size − arc_meta_used − abd_chunk_waste_size。缺少计数时差额为 null。

参考 [OpenZFS 2.4.4 ABD 分配与计数](https://github.com/openzfs/zfs/blob/zfs-2.4.4/module/os/linux/zfs/abd_os.c) 和 [Linux 内核栈分配](https://docs.kernel.org/mm/vmalloced-kernel-stacks.html)。

参考 [Linux 内核 meminfo 说明](https://docs.kernel.org/filesystems/proc.html#meminfo) 和 [OpenZFS 2.4.4 ARC 记账实现](https://github.com/openzfs/zfs/blob/zfs-2.4.4/module/zfs/arc.c#L2626-L2669)。

### 核心温度与频率

打开页面时核心详情默认折叠。点击「CPU信息」趋势图下方的“查看详情”可在两张卡片下方展开全部核心，再次点击可收起。每 5 秒更新数据时，展开状态保持不变。

每张核心卡片将两层半透明面积图叠在同一时间轴上。温度层在频率层之上。玫瑰色表示温度，范围固定为 0–100 °C。蓝色表示该核心的频率，范围固定为 0–4.7 GHz。悬停时可同时查看同一时刻的两项读数。

采集程序复用整机频率的同一批读数，按 Linux CPU 拓扑的 `core_id` 与 `coretemp` 的 `Core N` 对应。拓扑文件缺失时尝试从 `/proc/cpuinfo` 获取物理核心编号。同核多个在线线程取有效频率的平均值。无法匹配、跨封装或跨芯片重复编号时，卡片保留温度，频率显示为“—”。每个核心在 `GET /api/status` 的 `sensors` 记录中增加 `freq_mhz` 和 `freq_trend_mhz`，频率历史与温度历史逐点对应，缺测记作 `null`。

### 明暗主题

卡片名称和硬盘型号使用粗体。深色主题使用深蓝灰底色，浅色主题使用浅蓝灰底色。两种主题分别设置曲线与图例的颜色和填充透明度。

右上角默认选择「自动」。以运行监控服务的宿主机本地时间为准，每天 06:00 切换为浅色，18:00 切换为深色。打开面板时读取服务器本地时间，之后随每次状态刷新校时。浏览器的时区和系统时间不影响自动切换，无需定位或联网查询。

选择「浅色」或「深色」可固定主题。浏览器会在本地记住选择，切回「自动」即可恢复定时切换。禁用浏览器本地存储时，手动选择仅对当前页面有效。

### 半透明面积图

把鼠标移到趋势图内，竖线和圆点会标出横向位置最近的采样点，浮窗显示当时的读数和单位。已有读数的硬盘延迟在缺测时沿用上次读数，其余缺测位置显示“无数据”。移出图表或按 Esc 可关闭浮窗。页面刷新后，浮窗会按鼠标所在位置更新。卡片上的大号数字始终显示当前读数。

CPU 卡片显示四列读数。第一行是色标和名称，第二行是数值和单位。各核心和其他独立指标保持标题与读数在左、趋势图在右的布局，窄屏时图表移至读数下方。

桌面和移动端的趋势图、ARC 详情中的分段条都使用直角，外层卡片保留圆角。趋势图使用统一底色和 1 px 平滑曲线，曲线下方的同色填充向底部逐渐变透明。CPU Package 和核心温度显示在对应图表的最上层。

面板对 CPU、温度、风扇和磁盘 I/O 的连续采样做五点加权平滑，保留每段首尾和最高、最低读数。内存曲线保留每个采样点。所有曲线均使用单调三次插值连接相邻点，读写延迟缺测时维持上次读数的高度，其他曲线在缺测处断开。平滑只影响绘图，卡片、悬停读数和 API 仍使用原始数据。

系统信息中的趋势图纵轴范围固定。超出范围的采样点贴着图表边界显示，卡片和悬停提示仍显示实测值。

| 指标 | 纵轴范围 |
| --- | --- |
| CPU 使用率 | 0–100% |
| CPU 平均频率、各核心频率 | 0–4.7 GHz |
| CPU 风扇、SSD 风扇 | 0–8000 RPM |
| 所有温度 | 0–100 °C |

「CPU信息」中的占用为蓝色，频率为紫罗兰色，温度为暖橙色，风扇为青绿色。下方 SSD 风扇为薄荷绿，ACPI 温度为橙色。通道缺失或核心编号不连续时，各项指标的配色保持不变。告警仍由状态文字和告警色标识。

### 温度卡片顺序

展开详情后，核心按编号升序排列。桌面端每行四个核心，中等宽度每行两个，屏幕宽度不超过 355 像素时每行一个。

网页按这台 MS-03 的 `coretemp` 原始编号显示核心名称。某个通道缺失时，其余核心的名称保持不变。其他编号和 API 返回的标签保留原样。

| 原始核心编号 | 网页显示 |
| --- | --- |
| 0、4、8、12 | P-Core 1、P-Core 2、P-Core 3、P-Core 4 |
| 16–23 | E-Core 1–8 |
| 32–35 | L-Core 1–4 |

### 硬盘信息

每张卡片显示设备、型号、SMART 状态和温度。左图叠加读取速度、写入速度和 I/O负载，右图叠加读取延迟、写入延迟和实时IOPS。悬停图表查看同一时刻的三项读数，悬停指标名可查看当前量程。负载固定为 0–100%，速度、延迟和 IOPS 分别从 0–500 MB/s、0–1 ms、0–25,000 次/s 起，按当前历史峰值加倍扩展。每块盘的读写速度共用量程，读写延迟也共用量程。

硬盘型号固定单行显示。桌面布局按最长型号分配左栏宽度，两张图表等量缩短，各硬盘的图表起点保持对齐。图表缩到最小宽度后才减小型号字号。极长的型号可悬停查看全文。

每 5 秒从 [Linux 块设备统计](https://docs.kernel.org/block/stat.html) 读取整盘或命名空间的计数，按单调时钟测得的实际间隔计算增量，不重复计算分区，也不增加 SMART 命令。首次采样、计数器回退、设备替换或统计缺失时，速度、负载和 IOPS 曲线对应位置留空。服务启动后需要两次有效的速率读数才能绘制曲线。

温度、标识、SMART 详情和 I/O 指标暂时缺失时，卡片沿用同一块盘上次有效的读数。读写延迟各自沿用上次读数，卡片、曲线和悬停提示一致。延迟不加下划线，其他沿用值保留点状下划线。将鼠标移到对应数字可查看原采样时间。新采到的 0 会立即显示，SMART 的本轮健康状态和告警始终保留。尚无有效值时，页面根据情况提示待采样、未读取或未提供。刷新网页保留历史值，重启采集服务、移除或更换硬盘会清除对应缓存。

| 指标 | 每块盘的 `io` 字段 | 计算方式 |
| --- | --- | --- |
| 读取和写入速度 | `read_mbps`、`write_mbps` | 读取或写入的扇区增量 × 512 ÷ 采样秒数 ÷ 1,000,000，以 MB/s 显示。 |
| I/O负载 | `busy_pct` | 设备活跃毫秒数增量 ÷ 采样毫秒数 × 100%，上限 100%。多队列设备的忙碌时间占比不能直接表示带宽饱和度。 |
| 读取和写入延迟 | `read_ms`、`write_ms` | 分别用读、写耗时增量除以对应的完成请求数增量，单位为 ms。缺测时延续该方向上一次有效延迟，直到取得新读数。首次取得读数前保持空缺。 |
| 实时IOPS | `iops` | 已完成的读写请求数增量之和 ÷ 采样秒数。单独统计的 discard、flush 不计入。 |

`/api/status` 中的 `disks[].io.trend` 按上述字段各保存至多 120 个采样点。每个 NVMe 控制器只采集一次 SMART。多个命名空间的读写计数合并，延迟按完成请求数加权。若同一周期多个命名空间都有忙碌时间，无法从各自计数确定重叠时长，负载留空。多个控制器共享同一命名空间且无法独立归属时，不把同一份 I/O 重复分摊给各控制器。

点击卡片展开设备标识。NVMe 详情包含两行共 12 项指标，通电时间紧邻通电次数。末项“高温累计时间”取 [NVMe SMART](https://manpages.debian.org/trixie/libnvme-dev/nvme_smart_log.2.en.html) 的 `warning_temp_time` 与 `critical_comp_time` 之和，以分钟计，分别覆盖警告和临界温度区间。若设备或 smartctl 未提供任一计数，则 `metrics.hot_minutes` 为 `null`。ATA 和 SCSI 设备保留各自能读取的属性。

| 详情 | API 字段 | 数据来源 |
| --- | --- | --- |
| 容量 | `capacity` | 设备报告的字节容量，按十进制 TB 或 GB 显示。 |
| 序列号 | `serial` | 优先读取 sysfs 的 serial 属性，缺失时使用同一轮 smartctl 返回的 serial_number。不会为查序列号额外唤醒休眠盘。 |
| 总线地址 | `pci_bdf` | 从解析后的路径中选取最靠近设备的 PCI 地址，例如 `0000:04:00.0`。NVMe 显示端点地址，SATA、SAS 等显示上游控制器地址，因此多块盘可能共用一个地址。 |
| PCIe 链路 | `pcie_link` | NVMe 端点的 `current_link_speed` 和 `current_link_width`。显示当前协商代际和通道宽度，例如 4.0 ×4。 |
| PCIe 路径 | `pcie_path` | 解析 `/sys/class/nvme/<控制器>`、`/sys/block/<设备>/device` 等软链接后得到的完整设备路径，保留途经的 PCI 桥。 |

API 的原始字段和 `io.trend` 保留缺测值。若历史窗口起点处已在沿用旧延迟，`io.latency_start` 提供该时刻对应的 `read_ms` 或 `write_ms`，便于刷新时恢复曲线。仅当卡片需要沿用旧值时，`disks[].last_good` 才包含相应的 `fields`、`metrics` 或 `io` 字段，分别用 `value` 和 `at` 记录上次有效值及其 Unix 时间戳（秒）。可用 `readlink -f /sys/class/nvme/nvme0` 或 `readlink -f /sys/block/sda/device` 核对路径，设备名按实际情况替换。

## 传感器检测与排错

```bash
ms03-sensors
cat /sys/module/ms03_it5571/version
dkms status -m minisforum-ms03-it5571
modinfo -F version ms03_it5571
journalctl -k -b | grep -Ei 'ms03_it5571|PMC2|module verification'
```

- `ms03-sensors` 使用 `sensors -u` 按芯片名读取系统传感器，逐一检查 IT5571 的风扇转速。退出码 1 表示未发现设备，2 表示没有可读转速，3 表示 lm-sensors 未列出芯片，4 表示旧版驱动仍在运行，需要重启以切换到新版。安装期间不运行 [sensors-detect 的全总线探测](https://manpages.debian.org/trixie/lm-sensors/sensors-detect.8.en.html)。
- 若缺少当前内核头文件，按上文补齐后执行 `dpkg-reconfigure minisforum-ms03-it5571`。如果包尚未配置成功，用 `dpkg --configure minisforum-ms03-it5571`。启用 Secure Boot 的机器可能还需按发行版说明完成 DKMS 签名密钥登记。
- 若提示 PMC2 被占用，请检查旧模块或其他硬件工具。旧模块仍在使用时，保存工作并在维护窗口重启。不要强制占用端口或关闭 ACPI。
- 没有发现 IT5571 时面板仍可显示系统提供的 CPU 温度和磁盘数据。用 `minisforum-monitor status` 查看最近快照。网页能打开不能证明驱动已成功读取硬件。

## 从源码构建与移除

```bash
bash build.sh
python3 -B -m unittest discover -s tests -v
(cd dist && sha256sum -c *.sha256)
```

构建需要 Bash、GNU coreutils 和 Debian 的 dpkg 工具，无需 root。测试在临时目录模拟 DMI、hwmon、网络和维护脚本，不访问真实 EC。安装 Node.js 后还会测试面板渲染和核心排序。GitHub Actions 另用实际内核头文件验证 DKMS。移除时执行 `apt remove minisforum-ms03-it5571`，如需同时清除包管理的配置，使用 `apt purge minisforum-ms03-it5571`。

## 版本保留

仓库只保留最新正式版及其版本标签。新版本发布并通过 DEB 和 SHA256 附件校验后，GitHub Actions 会清理旧版 Release、附件和对应的版本标签。旧版本的下载链接届时失效，提交历史保留。请使用[最新发布页](https://github.com/shenlijun/minisforum-ms03-it5571/releases/latest)获取安装包。

## 来源与许可

GPL-2.0-only，详见 [LICENSE](LICENSE)。本社区项目与设备厂商无隶属关系，由ChatGPT生成，仅供测试使用，产生的不利后果须由使用者自行承担。

- [MS-03 驱动源码](https://github.com/shenlijun/minisforum-ms03-it5571/blob/main/driver/ms03_it5571.c) 基于 [ltdstudio/minisforum-n5-it5571](https://github.com/ltdstudio/minisforum-n5-it5571) 和 [SirRenix/minisforum-n5pro-fan-proxmox](https://github.com/SirRenix/minisforum-n5pro-fan-proxmox) 改编，仅保留 PTWSA 主板的只读监测功能。
- [Web 面板与采集程序](https://github.com/shenlijun/minisforum-ms03-it5571/tree/main/monitor) 参考了 [SirRenix/n5-fangov](https://github.com/SirRenix/n5-fangov) 的设计，提供局域网监控、传感器趋势和硬盘 SMART 信息。
