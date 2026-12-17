---
title: DSA 与跨层索引复用
domain: kernels-compilers
status: draft
owner: maintainers
authors:
  - Ikarosy
license: CC-BY-4.0
updated: 2026-12-17
---

# DSA 与跨层索引复用

生成一个 token 时，如果历史中有 131,072 个位置，主注意力只读其中 2,048 个，谁来找出这 2,048 个位置？DeepSeek Sparse Attention（DSA）先用较小的索引器打分，再让主注意力在选中的位置上计算。索引器的扫描、Top-K 和离散读取都需要时间。

[打开 DSA 交互演示，调整查询、头权重、Top-K、层号和上下文长度](../assets/ai-infra/deepseek-sparse-attention.html)。小图使用教学向量。层号从 0 开始，仅比较各模型的文本主干，不计额外的多 token 预测层。

## 一个查询如何选出位置

在 DeepSeek-V3.2 中，Lightning Indexer 为查询 t 生成 64 个 128 维查询向量和 64 个标量权重。每个可见位置 s 提供一个共享的 128 维索引键。[模型配置](https://huggingface.co/deepseek-ai/DeepSeek-V3.2/blob/main/config.json)区分了索引头与主注意力头。将缩放因子并入权重后，可以用下面的伪代码表示单个查询的打分过程。

```python
# Q: [H, d]，K: [L, d] 仅含当前查询可见的位置，w: [H]
per_head = (Q @ K.T).relu()
scores = (per_head * w[:, None]).sum(dim=0)
ids = scores.topk(min(2048, K.shape[0])).indices
```

先对每个头的点积做 ReLU，再乘可正可负的权重。对头求和后，每个位置只剩一个分数。用演示里的两个头手算一遍，令 `q1 = (1, 1)`、`q2 = (1, −1)`，权重为 0.8 和 0.6。

| 位置 | 索引键 | 两个点积 | ReLU 后加权求和 |
| --- | --- | --- | ---: |
| 0 | (1, 2) | 3、−1 | 2.4 |
| 1 | (1, −2) | −1、3 | 1.8 |
| 2 | (2, 0) | 2、2 | 2.8 |
| 3 | (−1, 0) | −1、−1 | 0 |

取 Top-2 得到位置 2 和 0。把第二个权重调成 0，位置 0 就会排到位置 2 前面。正式模型最多选 2,048 个位置，128 个 MLA 主注意力头共用下标，各头再计算自己的注意力分数和 Softmax。索引分数不直接作为对 V 的加权系数。当前查询没有选中的 KV，后面的查询仍然可能用到。

[DeepSeek-V3.2 技术报告 `2.1](https://arxiv.org/html/2512.02556v1#S2.SS1) 描述了训练过程。预热时冻结主模型，将稠密注意力的跨头总和沿位置归一化作为目标，用 KL 散度训练索引器。进入稀疏训练后，在入选位置上对齐，主模型与索引器各自接收对应损失的梯度。具体投影、RoPE、旋转和量化见[模型实现](https://huggingface.co/deepseek-ai/DeepSeek-V3.2/blob/main/inference/model.py)。

## 先压缩，再选择

[DeepSeek-V4](https://arxiv.org/html/2606.19348v1#S2.SS3) 保留最近 128 个原始位置的滑窗，并按层组合不同的全局分支。在长度 131,072 的最后一个查询上，假设压缩分组都已完整，下表只数全局分支的逻辑条目。

| 分支 | 候选条目 | 进入主注意力的全局条目 |
| --- | ---: | ---: |
| V3.2，按原始位置选 | 131,072 | 2,048 |
| V4-Flash CSA，每 4 个 token 形成一个条目 | 32,768 | 512 |
| V4-Pro CSA，同样按 4 压缩 | 32,768 | 1,024 |
| V4 HCA，每 128 个 token 形成一个条目 | 1,024 | 1,024，全部读取 |

CSA 的压缩器可以利用前一组和当前组。以一个通道为例，前一组 4 个值都是 1，门控 logits 为 0，当前组 4 个值都是 5，门控 logits 为 ln 3。对 8 个门控值做 Softmax，两组每项分别得到 1/16 和 3/16，池化结果为 `4 × 1/16 + 20 × 3/16 = 4`。这里每 4 个 token 产出一个条目，参与池化的感受野却可以更宽。各层配置见 [Flash](https://huggingface.co/deepseek-ai/DeepSeek-V4-Flash/blob/main/config.json)、[Pro](https://huggingface.co/deepseek-ai/DeepSeek-V4-Pro/blob/main/config.json) 和[压缩器实现](https://huggingface.co/deepseek-ai/DeepSeek-V4-Flash/blob/main/inference/model.py)。

## 跨层传递的是下标还是 KV

[DeepSeek-V4.1-Flash 的文本配置](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/blob/main/config.json) 分别列出 `kv_source_layer_ids` 和 `index_source_layer_ids`。沿着演示追踪第 25 层，可以看到两条不同的依赖。

| 层 | 全局 KV 和索引键的来源 | 本层采用的下标 |
| --- | --- | --- |
| 20（Full） | 本层生成 | 本层选取，另建候选池 |
| 24（Reindex） | 第 20 层 | 第 24 层在候选池中重选 |
| 25（Reuse） | 第 20 层 | 沿用第 24 层的选择 |

每层仍计算自己的主查询和滑窗 KV。第 20 层除选出最多 512 个位置，还按每 8 个位置分块，以块内最高分排序并优先保留最新可见块。至多 2,048 块覆盖至多 16,384 个位置。注意[参考实现](https://huggingface.co/deepseek-ai/DeepSeek-V4.1-Flash/blob/main/inference/model.py)可先计算分数再屏蔽池外项。候选池大小不能直接换算成实际点积次数。

[GLM-5.3 的配置](https://huggingface.co/zai-org/GLM-5.3/blob/main/config.json)给出了另一种组合。78 层主干的前 3 层运行索引器，随后第 3 至 5 层沿用第 2 层的下标，第 6 层重新选择。32 个 128 维索引头最多选 2,048 个原始位置，64 个主注意力头使用这些下标。Shared 层仍读取自己的主 KV。这里的 full 表示执行索引器，主注意力仍然稀疏。参见 [IndexShare 实现](https://github.com/huggingface/transformers/blob/main/src/transformers/models/glm_moe_dsa/modeling_glm_moe_dsa.py)。

## 怎样验证长上下文收益

1. 固定 batch、上下文分布和精度，分别测 Prefill 和 Decode。V3.2 单个查询扫描 L 个索引键，整段因果 Prefill 的索引打分仍随长度呈平方增长。
2. 拆开索引打分、Top-K、按下标读取 KV、主注意力、跨层复用的时间。确认实际 kernel 是否跳过未选位置，记录离散读取导致的带宽损失。
3. 分开统计[驻留 KV](../03-inference-systems/kv-cache.md)、索引键、临时缓冲及实际读字节。对相同任务报告质量、TTFT 和 TPOT。上表的逻辑条目数不能直接推出加速比或显存节省比例。

更多背景见 [Attention 机制与计算模式](attention-computation-patterns.md)。
