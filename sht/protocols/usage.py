"""usage 归一化：把三种协议的 usage 字段统一成同一组属性。

统一字段（与 shell-tool 既有 print_usage_stats / context_window 兼容）：
prompt_tokens / completion_tokens / prompt_cache_hit_tokens /
prompt_cache_miss_tokens / total_tokens / reasoning_tokens。
"""
from types import SimpleNamespace

USAGE_FIELDS = (
    'prompt_tokens',
    'completion_tokens',
    'prompt_cache_hit_tokens',
    'prompt_cache_miss_tokens',
    'total_tokens',
    'reasoning_tokens',
)


def _uget(obj, key, default=None):
    """统一读取字段：兼容 dict 与对象两种承载。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def normalize_responses_usage(usage):
    """Responses API usage → 通用属性对象。

    字段：input_tokens / output_tokens / input_tokens_details.cached_tokens /
    output_tokens_details.reasoning_tokens。
    """
    if not usage:
        return None
    input_tokens = _uget(usage, 'input_tokens', 0) or 0
    output_tokens = _uget(usage, 'output_tokens', 0) or 0

    cached = 0
    input_details = _uget(usage, 'input_tokens_details')
    if input_details is not None:
        cached = _uget(input_details, 'cached_tokens', 0) or 0

    reasoning_tokens = 0
    output_details = _uget(usage, 'output_tokens_details')
    if output_details is not None:
        reasoning_tokens = _uget(output_details, 'reasoning_tokens', 0) or 0

    return SimpleNamespace(
        prompt_tokens=input_tokens,
        completion_tokens=output_tokens,
        prompt_cache_hit_tokens=cached,
        prompt_cache_miss_tokens=input_tokens - cached,
        total_tokens=input_tokens + output_tokens,
        reasoning_tokens=reasoning_tokens,
    )


def normalize_chat_usage(usage):
    """Chat Completions usage → 通用属性对象。

    兼容两种缓存字段表达：
    - DeepSeek 直出 prompt_cache_hit_tokens / prompt_cache_miss_tokens
    - OpenAI 标准 prompt_tokens_details.cached_tokens（miss = input - cached）
    """
    if not usage:
        return None
    input_tokens = _uget(usage, 'prompt_tokens', 0) or 0
    output_tokens = _uget(usage, 'completion_tokens', 0) or 0

    hit = _uget(usage, 'prompt_cache_hit_tokens')
    miss = _uget(usage, 'prompt_cache_miss_tokens')
    if hit is None:
        cached = 0
        input_details = _uget(usage, 'prompt_tokens_details')
        if input_details is not None:
            cached = _uget(input_details, 'cached_tokens', 0) or 0
        hit = cached
        miss = input_tokens - cached
    else:
        hit = hit or 0
        if miss is None:
            miss = input_tokens - hit

    reasoning_tokens = 0
    output_details = _uget(usage, 'completion_tokens_details')
    if output_details is not None:
        reasoning_tokens = _uget(output_details, 'reasoning_tokens', 0) or 0

    return SimpleNamespace(
        prompt_tokens=input_tokens,
        completion_tokens=output_tokens,
        prompt_cache_hit_tokens=hit,
        prompt_cache_miss_tokens=miss,
        total_tokens=_uget(usage, 'total_tokens') or (input_tokens + output_tokens),
        reasoning_tokens=reasoning_tokens,
    )


def normalize_messages_usage(usage):
    """Anthropic Messages usage → 通用属性对象。

    Anthropic 的 input_tokens 是「未读缓存且未写缓存」的输入量，缓存读写各自单列：
    prompt_tokens = input_tokens + cache_creation_input_tokens + cache_read_input_tokens；
    命中 = cache_read_input_tokens；未命中 = input_tokens + cache_creation_input_tokens。
    Anthropic 无独立 reasoning_tokens 字段。
    """
    if not usage:
        return None
    input_tokens = _uget(usage, 'input_tokens', 0) or 0
    cache_creation = _uget(usage, 'cache_creation_input_tokens', 0) or 0
    cache_read = _uget(usage, 'cache_read_input_tokens', 0) or 0
    output_tokens = _uget(usage, 'output_tokens', 0) or 0
    prompt = input_tokens + cache_creation + cache_read
    return SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=output_tokens,
        prompt_cache_hit_tokens=cache_read,
        prompt_cache_miss_tokens=input_tokens + cache_creation,
        total_tokens=prompt + output_tokens,
        reasoning_tokens=0,
    )


def add_usage(total, usage):
    """把单次请求的 usage 逐项累加到总计，返回覆盖整轮对话的总用量。

    工具调用循环中每次请求都会返回各自独立的 usage，首次调用创建累计对象，
    之后每轮相加，避免只保留最后一次请求、导致统计与官方账单对不上。
    """
    if usage is None:
        return total
    if total is None:
        total = SimpleNamespace(**{f: 0 for f in USAGE_FIELDS})
    for f in USAGE_FIELDS:
        setattr(total, f, getattr(total, f, 0) + (getattr(usage, f, 0) or 0))
    return total
