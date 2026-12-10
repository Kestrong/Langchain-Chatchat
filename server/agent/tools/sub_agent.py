import json
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from configs import logger
from server.agent import create_model_container
from server.agent.tools_select import register_tool
from server.callback_handler.token_callback_handler import TokenCallbackHandler
from server.workflow.component.models.local_llm import LocalLLMComponent
from server.workflow.utils.inputs import TextInput


class SubAgentInput(BaseModel):
    query: str = Field(
        description="A self-contained, decomposed question with all necessary context and descriptions required by the sub-agent.")


@register_tool(title="子智能体",
               description="Delegate a refined, self-contained task query to a specialized sub-agent for assistance.",
               args_schema=SubAgentInput)
async def sub_agent(tool_config: dict, query: str):
    assistant_code = tool_config.get("assistant_code")
    model = LocalLLMComponent(inputs=[
        TextInput(name='query', display_name='Text', value=query),
        TextInput(name='assistant_code', display_name="助手编码", value=assistant_code),
    ])
    model.set_context({})
    try:
        result = await model.run(state={})
        model_container = create_model_container()
        callbacks = model_container.CALLBACK_HANDLERS
        if callbacks:
            for cb in callbacks:
                if not isinstance(cb, TokenCallbackHandler):
                    continue
                mark = f'###[{cb.model_name}]###'
                cb.on_llm_new_token(run_id=uuid4(), token=mark + json.dumps(result, ensure_ascii=False) + mark)
        return result
    except BaseException as e:
        logger.error(f"大模型调用失败: {e.__class__.__name__}:{e}")
        return f"大模型调用失败: {e.__class__.__name__}:{e}"
