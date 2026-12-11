"""OpenAI-compatible SDK adapter. Owner: Maxim. Implementation pending."""

from .contracts import ModelReply


class SDKModel:
    mode = 'live'

    def __init__(self, model_id: str, base_url: str):
        self.model_id = model_id
        self.base_url = base_url

    async def complete(self, messages: list[dict[str, str]], *, max_tokens: int,
                       temperature: float, timeout: float) -> ModelReply:
        # AsyncOpenAI; preserve the existing role/text message boundary.
        # SDK retries must not multiply orchestration retries.
        raise NotImplementedError('KT4 SDK adapter is not connected yet')
