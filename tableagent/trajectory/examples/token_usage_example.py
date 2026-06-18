"""
Token 计算功能使用示例

展示如何在 trajectory 中使用 token 计算功能
"""
import asyncio
from typing import Dict, List

from tableagent.trajectory import (
    TrajectoryManager,
    TrajectoryCollector,
    TokenCalculator,
    TokenUsage,
    TokenAggregator,
    calculate_tokens,
)


def example_1_basic_token_count():
    """
    示例 1: 基础 token 计算
    """
    print("=== 示例 1: 基础 token 计算 ===\n")
    
    text = "这是一个测试文本，用于演示 token 计算功能。"
    
    # 计算单个文本的 token 数量
    token_count = calculate_tokens(text, model="gpt-4")
    print(f"文本: {text}")
    print(f"Token 数量: {token_count}\n")
    
    # 使用 TokenCalculator
    calculator = TokenCalculator(model="gpt-4")
    token_count = calculator.count_tokens(text)
    print(f"使用 TokenCalculator: {token_count}\n")


def example_2_message_token_count():
    """
    示例 2: 计算消息列表的 token 数量
    """
    print("=== 示例 2: 消息列表 token 计算 ===\n")
    
    messages = [
        {"role": "system", "content": "你是一个表格处理专家。"},
        {"role": "user", "content": "请帮我分析这个表格数据。"},
        {"role": "assistant", "content": "好的，请提供表格数据。"},
    ]
    
    calculator = TokenCalculator(model="gpt-4")
    
    # 计算每条消息的 token 数量
    for msg in messages:
        tokens = calculator.count_tokens(msg["content"])
        print(f"{msg['role']}: {msg['content'][:30]}... ({tokens} tokens)")
    
    # 计算总 token 数量
    total_tokens = calculator.count_messages_tokens(messages)
    print(f"\n总 token 数量: {total_tokens}\n")


def example_3_calculate_usage():
    """
    示例 3: 计算 LLM 调用的 token 使用量
    """
    print("=== 示例 3: 计算 LLM 调用 token 使用量 ===\n")
    
    messages = [
        {"role": "system", "content": "你是一个表格处理专家。"},
        {"role": "user", "content": "请帮我分析这个表格数据。"},
    ]
    
    response = "好的，我分析了表格数据，发现以下洞察..."
    
    calculator = TokenCalculator(model="gpt-4")
    usage = calculator.calculate_usage(messages, response)
    
    print(f"Prompt tokens: {usage.prompt_tokens}")
    print(f"Completion tokens: {usage.completion_tokens}")
    print(f"Total tokens: {usage.total_tokens}\n")
    
    # 转换为字典格式
    usage_dict = usage.to_dict()
    print(f"字典格式: {usage_dict}\n")


def example_4_estimate_cost():
    """
    示例 4: 估算成本
    """
    print("=== 示例 4: 估算成本 ===\n")
    
    messages = [
        {"role": "system", "content": "你是一个表格处理专家。"},
        {"role": "user", "content": "请帮我分析这个表格数据。"},
    ]
    
    response = "好的，我分析了表格数据，发现以下洞察..."
    
    calculator = TokenCalculator(model="gpt-4o")
    usage = calculator.calculate_usage(messages, response)
    
    # 估算成本
    cost = calculator.estimate_cost(usage)
    
    print(f"Token 使用量:")
    print(f"  Prompt: {usage.prompt_tokens}")
    print(f"  Completion: {usage.completion_tokens}")
    print(f"  Total: {usage.total_tokens}")
    print(f"\n成本估算 (USD):")
    print(f"  Prompt cost: ${cost['prompt_cost']:.6f}")
    print(f"  Completion cost: ${cost['completion_cost']:.6f}")
    print(f"  Total cost: ${cost['total_cost']:.6f}\n")


def example_5_token_aggregator():
    """
    示例 5: Token 聚合器 - 汇总多次 LLM 调用
    """
    print("=== 示例 5: Token 聚合器 ===\n")
    
    aggregator = TokenAggregator()
    
    # 模拟多次 LLM 调用
    calls = [
        {"prompt": 100, "completion": 50, "total": 150},
        {"prompt": 200, "completion": 100, "total": 300},
        {"prompt": 150, "completion": 75, "total": 225},
    ]
    
    for i, usage in enumerate(calls, 1):
        aggregator.add_usage(usage, model="gpt-4o")
        print(f"调用 {i}: {usage}")
    
    # 获取汇总信息
    summary = aggregator.get_summary()
    print(f"\n汇总信息:")
    print(f"  总调用次数: {summary['call_count']}")
    print(f"  总 tokens: {summary['total_tokens']['total']}")
    print(f"  Prompt tokens: {summary['total_tokens']['prompt']}")
    print(f"  Completion tokens: {summary['total_tokens']['completion']}")
    print(f"  按模型统计: {summary['by_model']}\n")


def example_6_collector_with_auto_token_calculation():
    """
    示例 6: TrajectoryCollector 自动计算 token
    """
    print("=== 示例 6: Collector 自动计算 token ===\n")
    
    # 创建收集器，启用自动 token 计算
    collector = TrajectoryCollector(
        auto_calculate_tokens=True,
        default_model="gpt-4o"
    )
    
    collector.start(
        inputs={"query": "分析表格数据"},
        metadata={"workflow": "table_analysis"}
    )
    
    # 模拟 LLM 调用
    collector.on_node_start("analyze", "agent")
    
    messages = [
        {"role": "system", "content": "你是一个表格分析专家。"},
        {"role": "user", "content": "请分析这个表格。"},
    ]
    response = "根据分析，表格数据呈现以下趋势..."
    
    # 记录 LLM 调用（不提供 token_usage，让收集器自动计算）
    collector.on_llm_call(
        model="gpt-4o",
        messages=messages,
        response=response,
        duration_ms=1500
    )
    
    collector.on_node_end(output={"analysis": "完成"})
    
    # 完成记录
    steps, statistics = collector.finish()
    
    print(f"步骤数量: {len(steps)}")
    print(f"总耗时: {statistics['total_duration_ms']:.2f}ms")
    print(f"Token 使用统计:")
    print(f"  {statistics['token_usage']}\n")


def example_7_trajectory_manager_with_tokens():
    """
    示例 7: TrajectoryManager 完整流程（包含 token 统计）
    """
    print("=== 示例 7: TrajectoryManager 完整流程 ===\n")
    
    # 创建管理器
    manager = TrajectoryManager(output_dir="./trajectories")
    
    # 开始记录
    manager.start_recording(
        inputs={"query": "分析表格数据"},
        metadata={"user_id": "user_001"}
    )
    
    # 获取收集器
    collector = manager.collector
    
    # 模拟多个 LLM 调用
    collector.on_node_start("extract", "agent")
    collector.on_llm_call(
        model="gpt-4o",
        messages=[{"role": "user", "content": "提取表格"}],
        response="表格已提取",
        duration_ms=1000
    )
    collector.on_node_end(output={"tables": []})
    
    collector.on_node_start("analyze", "agent")
    collector.on_llm_call(
        model="gpt-4o",
        messages=[{"role": "user", "content": "分析表格"}],
        response="分析完成",
        duration_ms=1500
    )
    collector.on_node_end(output={"analysis": "完成"})
    
    # 获取 token 使用统计
    token_usage = collector.get_token_usage()
    print(f"Token 使用统计:")
    print(f"  {token_usage}\n")


def example_8_multi_model_comparison():
    """
    示例 8: 多模型 token 对比
    """
    print("=== 示例 8: 多模型 token 对比 ===\n")
    
    text = "这是一个测试文本，用于对比不同模型的 token 计算结果。"
    
    models = ["gpt-4", "gpt-4o", "gpt-3.5-turbo", "claude-3"]
    
    print(f"文本: {text}\n")
    print("Token 数量对比:")
    for model in models:
        calculator = TokenCalculator(model)
        tokens = calculator.count_tokens(text)
        print(f"  {model}: {tokens} tokens")
    print()


if __name__ == "__main__":
    # 运行所有示例
    example_1_basic_token_count()
    example_2_message_token_count()
    example_3_calculate_usage()
    example_4_estimate_cost()
    example_5_token_aggregator()
    example_6_collector_with_auto_token_calculation()
    example_7_trajectory_manager_with_tokens()
    example_8_multi_model_comparison()
    
    print("所有示例运行完成！")
