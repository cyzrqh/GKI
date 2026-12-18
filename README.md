用于编译安卓、欧加真内核

## 管理器联合编译

在 GKI 或欧加真工作流的「管理器联合编译」框填写编号，用 `+` 连接。填 `2+4+6` 会在同一次运行中编译 BakaSU、KernelSU 和 FinaSU，并统一核验产物。留空时使用上方的单选。

| 1 | 2 | 3 | 4 | 5 | 6 |
| --- | --- | --- | --- | --- | --- |
| SukiSU-Nova | BakaSU | KernelSU-Next | KernelSU | KowSU | FinaSU |

GKI 只需要 APK 时，操作选「仅编译管理器安装包」。选「编译内核」时，每个管理器都有自己的配套内核。联合编译时，若 Nova 官方源重试后仍不可用，或所选管理器暂无正式版且选择了正式版，运行摘要会注明跳过原因。

GKI 的「内核系列」默认不含 LTS。需要 LTS 时填 `all,lts` 或 `6.1,6.6,lts`。通过 API 触发工作流时，联合编译使用 `manager_combo`，原 `include_lts` 参数改为在 `kernel_versions` 末尾加 `,lts`。
