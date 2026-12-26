---
title: 推理图模式与重放档位
domain: kernels-compilers
status: draft
owner: maintainers
authors:
  - Ikarosy
license: CC-BY-4.0
updated: 2026-12-17
---

# 推理图模式与重放档位

在 Decode 的时间线上，如果前一个 kernel 已经结束，CPU 却还没提交下一个，设备就会等待。对反复运行的计算序列，运行时可以先捕获任务及依赖，随后一次提交整段。这个过程叫图重放（graph replay）。

[切换 Eager、分段图和整图，查看捕获与重放过程](../assets/ai-infra/graph-replay.html)。演示用 NPU 时间线说明原理，执行策略参考 [vLLM CUDA Graphs 设计](https://docs.vllm.ai/en/latest/design/cuda_graphs/)。具体平台需要核对 runner、注意力后端和支持的图模式。

## 为什么输入值可以变，地址要保持稳定

以固定缓冲区的捕获方式为例，推理服务为 8 个 token 分配静态输入，预热后记录 forward 的任务依赖与指针参数。下次只有 6 个有效 token 时，可以按以下顺序重放。

1. 选择能容纳当前 batch 的捕获规格，以下称为档位。若只有 4 和 8，选择 8。
2. 把 6 个有效输入写到已绑定的缓冲区，准备 2 个填充位置，同步更新位置、序列长度和 KV 写入元数据。
3. 提交重放，只采样有效输出。填充项不能污染真实请求的 KV，复用输出缓冲区前要确保旧结果已被消费或复制。

仅把 Python 变量重新绑定到另一个张量，不会更新图里记录的指针。固定地址与缓冲区生命周期见 [PyTorch CUDA Graphs](https://docs.pytorch.org/docs/stable/notes/cuda.html#cuda-graphs)。[TorchInductor](torchinductor.md) 的图编译还涉及算子变换和代码生成，图重放本身不会自动合并中间张量读写。

## Attention 在图内还是图外

序列长度、块表和写入槽位每步都会变。后端若能从固定缓冲区读取这些元数据，就有机会把 Attention 也捕获进图。否则可在此处切开，重放前后两个子图，单独下发 Attention。

| 策略 | 均匀 Decode | Prefill 或混合 batch |
| --- | --- | --- |
| `NONE` | Eager | Eager |
| `PIECEWISE` | 分段图 | 分段图 |
| `FULL` | 整图 | 整图 |
| `FULL_DECODE_ONLY` | 整图 | Eager |
| `FULL_AND_PIECEWISE` | 整图 | 分段图 |

表中假设后端支持相应策略且捕获规格可用。均匀 Decode 要满足实现规定的每请求查询长度。若投机长度不同，光看请求都处在生成阶段并不能判断是否匹配。后端能力不足时可能降级，运行时没有匹配图时也可能回退 Eager。

## 从本轮输入推导档位

**均匀验证。** 假设 [投机解码](../03-inference-systems/speculative-decoding.md) 每请求有 K 个候选，目标模型还要处理最后一个已确认 token。R 条请求的验证输入为 `R × (K + 1)`。K 为 1、最多 4 条请求时，可以测试 `[2, 4, 6, 8]`。3 条请求命中档位 6。若只有 8，需在支持占位请求的实现里补齐剩余 2 个位置。自回归草稿模型单步可能只处理 R 个 token，需按自己的输入另选档位。

**混合 batch。** 接着看[连续批处理中的预算例子](../03-inference-systems/batching.md)。三条请求分别处理 28、3、1 个 token，合计 32。按 token 总数选子图时可用 32 档。若整图还绑定 4 条请求的元数据，就需补齐一行请求信息。若同一实现只有 36 档，还要另补 4 个 token。补齐后的 36 个位置里只有 32 个有效输入，调度器不能用剩下的 4 个位置额外接纳工作。

## 多少档位合适

先从真实 trace 统计每轮的有效 token 数、请求数、查询长度分布与实际执行模式。比较 Eager、少量高频档位和更密档位时，保持模型、精度、并发和到达过程一致。

| 观察结果 | 下一步检查 |
| --- | --- |
| 图命中率低 | 区分形状不匹配、后端降级和未捕获的路径 |
| 命中率高但 TPOT 变化小 | 看填充比例、图外采样、[主机同步](operator-dispatch-sync.md)和设备执行占比 |
| 初始化变慢或 KV 容量下降 | 比较捕获时间、静态缓冲、workspace、流资源和峰值显存 |
| 大量中间读写仍然存在 | 另测[算子融合](triton.md)，核对逻辑流量及实际带宽 |

用 `Σ有效 token / Σ实际执行位置` 记录填充效率，同时报告 TTFT、TPOT、吞吐和回退频率。验证整图与 Eager 的有效输出、KV 更新和停止条件一致，特别覆盖档位边界及短请求退出后的下一轮。
