---
title: 算子下发与同步
domain: kernels-compilers
status: draft
owner: maintainers
authors:
  - Ikarosy
license: CC-BY-4.0
updated: 2026-12-17
---

# 算子下发与同步

假设 x、y 都在 NPU 上。Python 执行 `z = x + y` 后，CPU 通常可以继续提交下一个算子。若下一行是 `z.sum().item()`，CPU 必须等到设备给出结果。即使只取回一个数，这行代码也可能承担此前一串计算的等待时间。

[逐步查看 CPU、NPU、D2H 和 H2D 时间线](../assets/ai-infra/operator-dispatch-sync.html)。以下讨论普通 eager、异步执行及常规稠密张量。具体任务名称、同步点和内存分配行为需要针对后端与版本验证。

## CPU 能直接知道什么

一个连续的 FP16 张量 `hidden`，形状为 `[8, 128, 4096]`，步幅为 `[524288, 4096, 1]`。主机端可以根据元数据计算出 4,194,304 个元素，占 8 MiB。设备保存实际元素。按 [PyTorch 视图语义](https://docs.pytorch.org/docs/stable/tensor_view.html)，用 Python 整数取 `hidden[3]` 时，只需把视图起始偏移增加 `3 × 524288` 个元素。把这个视图放入列表也只会增加引用，原来的 8 MiB 存储仍会被保留。

| 代码或依赖 | 主机需要知道什么 | 可能看到的执行行为 |
| --- | --- | --- |
| `hidden.shape`、`len(bufs)` | 已有的形状或容器长度 | 一般无需读取设备数值 |
| `z = x + y` | 类型、形状、布局和地址 | 下发 Add，同一流中后续算子可依赖它 |
| `hidden[ids]`，ids 是一维整数张量 | 输出长度由 ids 的形状决定 | 设备执行索引读取，通常生成新存储 |
| `hidden[mask]`，mask 为布尔张量 | 有多少项为真 | 动态输出长度可能触发计数、回传和等待 |
| `if p[leaf] > eta`、`.item()` | 单元素的具体值 | 主机等相关计算完成并取回标量 |
| `.cpu()`、`.tolist()`、打印数值 | 实际数据 | 可能发生传输、同步或 Python 对象构造 |

D2H 表示从设备向主机传输，H2D 表示从主机向设备传输。主机等待某个标量时，设备可以继续执行已提交的工作。若此线程负责后续下发，队列耗尽后才会在设备侧出现空闲。显式流同步也能引起等待，即使没有传输数据。

## 把选择留在设备端

假设当前只需更新一个索引，`tau`、`leaf_id` 是设备上的同类型标量张量，`leaf` 是已知的 Python 整数。

```python
# Python 需要比较结果才能选择分支
if eta < p[leaf]:
    tau = leaf_id

# 在另一次等价试验中用下面这行替换上面的分支
tau = torch.where(eta < p[leaf], leaf_id, tau)
```

三参数 [torch.where](https://docs.pytorch.org/docs/main/generated/torch.where.html) 适合两边可广播、结果形状固定且都能安全求值的场景。它会先求出两边的输入，不能直接替代带副作用或依赖短路的分支。单参数 `torch.where(mask)` 返回非零位置，长度仍取决于 mask。若原任务要求压紧输出，保留原形状的选择操作会改变语义。

## 区分数据搬运和重复创建

每层都执行 `torch.arange(n, device=dev)` 时，设备可以直接生成序列。性能开销可能来自反复分配、初始化和下发。若 n 来自主机元数据且有明确上界，可在初始化阶段创建只读缓冲区。

```python
idx_buf = torch.arange(max_n, device=dev)
true_buf = torch.ones(max_n, dtype=torch.bool, device=dev)

# 热路径中，ids 是一维整数张量且 ids.numel() <= max_n
idx = idx_buf[:n]  # 0 <= n <= max_n
flags[ids] = true_buf[:ids.numel()]
```

切片共享存储，若调用方会改写数据或有并发请求，需先保证生命周期和隔离。标量常数可能直接作为算子参数，也可能触发转换、填充或广播。只有在 trace 中确认相应成本后，才值得用常驻缓冲区换取更少的任务。

## 用时间线定位瓶颈

1. 固定输入、预热并在测量窗口边界同步。区分主机提交耗时和设备完成耗时，避免在每层插入同步来计时。
2. 在 [msprof 时间线](../08-benchmark-capacity/ascend-profiling-msprof.md) 上对齐主机调用、拷贝、流依赖与 kernel。若一次取值很慢，先查它在等哪段上游工作。
3. 分别试验延后日志取值、批量回传、复用缓冲区。核对输出、峰值显存和 p95 单步时间。若还有连续的短 kernel 和空闲间隙，继续比较[图重放](graph-replay.md)与[算子融合](triton.md)。
