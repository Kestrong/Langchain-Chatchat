import asyncio
import io
import json
import mimetypes
import tarfile
import uuid
import zipfile
from pathlib import Path
from typing import AsyncIterable, Optional, List, Dict, Any, Union
from urllib.parse import quote

from fastapi import Body, Query
from fastapi import UploadFile, File
from starlette.requests import Request
from starlette.responses import StreamingResponse

from configs import LLM_MODELS, TEMPERATURE, HISTORY_LEN, logger, TOP_P, MAX_TEMP_FILE_SIZE, log_verbose
from server.agent import create_model_container, list_skills
from server.agent.callbacks import AgentExecutorAsyncIteratorCallbackHandler, AgentStatus
from server.agent.tools.skill import parse_skill_frontmatter
from server.agent.tools_select import get_available_tools
from server.callback_handler.conversation_callback_handler import ConversationCallbackHandler
from server.callback_handler.task_callback_handler import TaskCallbackHandler
from server.callback_handler.token_callback_handler import TokenCallbackHandler
from server.chat.chat import process_extra, input_extra
from server.chat.chat_type import ChatType
from server.chat.customize_agent.customize_agent_type import customize_agent_types
from server.chat.task_manager import task_manager
from server.chat.utils import History, un_format_online_llm_model, create_agent_executor, \
    parse_llm_token_inner_json, choose_response, unify_chat_files, get_tiktoken_num
from server.db.repository import add_message_to_db
from server.db.repository.chat_skill_repository import add_skill_to_db, update_skill_to_db, delete_skill_from_db, \
    get_skill_from_db, get_skill_detail_from_db, get_skill_by_name_from_db
from server.knowledge_base.oss import default_oss
from server.memory.conversation_db_buffer_memory import ConversationBufferDBMemory
from server.memory.conversation_window_buffer_memory import ConversationBufferWindowMemory
from server.memory.message_i18n import Message_I18N
from server.utils import wrap_done, get_ChatOpenAI, get_prompt_template, BaseResponse


async def agent_chat(query: str = Body(..., description="用户输入", examples=["恼羞成怒"]),
                     tag: str = Body(default="", description="会话标签"),
                     extra: Dict[str, Any] = Body({}, description="额外的属性"),
                     assistant_id: int = Body(-1, description="助手ID"),
                     knowledge_id: str = Body("", description="临时知识库ID"),
                     conversation_id: str = Body("", description="对话框ID"),
                     message_id: str = Body("", description="消息ID"),
                     history_len: int = Body(-1, description="从数据库中取历史消息的数量"),
                     history: List[History] = Body([],
                                                   description="历史对话",
                                                   examples=[[
                                                       {"role": "user", "content": "请使用知识库工具查询今天北京天气"},
                                                       {"role": "assistant",
                                                        "content": "使用天气查询工具查询到今天北京多云，10-14摄氏度，东北风2级，易感冒"}]]
                                                   ),
                     stream: bool = Body(False, description="流式输出"),
                     model_name: str = Body(LLM_MODELS[0], description="LLM 模型名称。"),
                     temperature: float = Body(TEMPERATURE, description="LLM 采样温度", ge=0.0, le=1.0),
                     max_tokens: Optional[int] = Body(None, description="限制LLM生成Token数量，默认None代表模型最大值"),
                     top_p: float = Body(TOP_P, description="LLM 核采样。勿与temperature同时设置", gt=0.0, lt=1.0),
                     prompt_name: str = Body("default",
                                             description="使用的prompt模板名称(在configs/prompt_config.py中配置)"),
                     tool_names: List[str] = Body([], description="工具的名称"),
                     skill_names: List[str] = Body([], description="技能的名称"),
                     store_message: bool = Body(True, description="是否保存消息到数据库"),
                     request: Request = None
                     ):
    if not message_id:
        message_id = uuid.uuid4().hex
    if not conversation_id:
        conversation_id = uuid.uuid4().hex
    customize_agent_type = extra.get("customize_agent_type") if extra else None
    if customize_agent_type and customize_agent_type in customize_agent_types:
        return await customize_agent_types.get(customize_agent_type)(query=query, history_len=history_len, tag=tag,
                                                                     history=history, tool_names=tool_names,
                                                                     stream=stream, model_name=model_name, extra=extra,
                                                                     temperature=temperature, assistant_id=assistant_id,
                                                                     conversation_id=conversation_id, top_p=top_p,
                                                                     store_message=store_message, max_tokens=max_tokens,
                                                                     prompt_name=prompt_name, request=request,
                                                                     knowledge_id=knowledge_id)
    un_format = un_format_online_llm_model(model_name)
    chat_type = ChatType.AGENT_CHAT.value
    history = [History.from_data(h) for h in history]
    model_container = create_model_container()
    if tool_names and 'load_skill_content' not in tool_names:
        tool_names.append('load_skill_content')
    if tool_names and 'load_skill_resource' not in tool_names:
        tool_names.append('load_skill_resource')
    available_tools, _ = await get_available_tools(tool_names)

    if not available_tools:
        return BaseResponse(code=500, msg=Message_I18N.API_TOOL_NOT_FOUND.value)
    chat_files = unify_chat_files(third_party_files=extra.pop('files', []), knowledge_id=knowledge_id, request=request)

    async def agent_chat_iterator(
            query: str,
            history: Optional[List[History]],
            model_name: str = LLM_MODELS[0],
            prompt_name: str = prompt_name,
    ) -> AsyncIterable[str]:
        nonlocal max_tokens
        callback = AgentExecutorAsyncIteratorCallbackHandler(model_name=model_name, )
        if isinstance(max_tokens, int) and max_tokens <= 0:
            max_tokens = None

        callbacks = [callback]
        add_message_to_db(chat_type=chat_type, query=query, conversation_id=conversation_id, tag=tag,
                          store=store_message, assistant_id=assistant_id, message_id=message_id,
                          metadata={'chat_files': chat_files} if chat_files else {}, )
        conversation_callback = ConversationCallbackHandler(model_name=model_name, conversation_id=conversation_id,
                                                            message_id=message_id, chat_type=chat_type,
                                                            query=query, agent=True, stream=stream)
        task_callback = TaskCallbackHandler(conversation_id=conversation_id, message_id=message_id, agent=True)
        token_callback = TokenCallbackHandler(model_name=model_name, message_id=message_id)
        callbacks.extend([conversation_callback, task_callback, token_callback])
        model_container.CALLBACK_HANDLERS.append(token_callback)
        # Enable langchain-chatchat to support langfuse
        import os
        langfuse_secret_key = os.environ.get('LANGFUSE_SECRET_KEY')
        langfuse_public_key = os.environ.get('LANGFUSE_PUBLIC_KEY')
        langfuse_host = os.environ.get('LANGFUSE_HOST')
        if langfuse_secret_key and langfuse_public_key and langfuse_host:
            from langfuse.callback import CallbackHandler
            langfuse_handler = CallbackHandler()
            callbacks.append(langfuse_handler)

        process_extra(stream=stream, model_name=model_name, extra=extra, conversation_id=conversation_id,
                      assistant_id=assistant_id, request=request)
        new_extra = input_extra(extra)
        model_container.EXTRA_ARGS.update(extra)

        model = get_ChatOpenAI(
            model_name=model_name,
            temperature=temperature,
            max_tokens=max_tokens,
            callbacks=[],
            top_p=top_p,
            enable_thinking=False,
            extra_body={"extra": extra} if un_format else None,
        )
        skills = list_skills(skill_names)
        prompt_template = get_prompt_template(chat_type, prompt_name)
        in_tuple = History(role="user", content=query, chat_files=chat_files).get_content_tuple(
            format_openai=not un_format)
        input_content, image_urls, input_len, _ = in_tuple
        input_template = History(role="user", content=prompt_template, ).to_msg_template(format_openai=not un_format,
                                                                                         image_urls=image_urls)
        prompt_length = input_len + get_tiktoken_num(prompt_template + str(skill_names) + skills + str(available_tools)
                                                     + str(tool_names) + str(new_extra))
        memory = ConversationBufferWindowMemory(model_name=model_name, return_messages=True,
                                                message_limit=max(HISTORY_LEN * 2, len(history) if history else 0),
                                                prompt_length=prompt_length)
        if history:
            for message in history:
                if message.role in ["user", "human"]:
                    memory.chat_memory.add_user_message(message.to_msg_tuple(format_openai=not un_format)[1])
                else:
                    memory.chat_memory.add_ai_message(message.content)
        elif conversation_id and history_len > 0:
            memory = ConversationBufferDBMemory(conversation_id=conversation_id,
                                                model_name=model_name, return_messages=True,
                                                prompt_length=prompt_length,
                                                message_limit=history_len)
        memory.input_key = "input"
        agent_executor = create_agent_executor(model, memory, skill_names, available_tools, input_template)
        while True:
            try:
                task = asyncio.create_task(wrap_done(
                    agent_executor.acall({"input": input_content, "extra": new_extra}, callbacks=callbacks,
                                         include_run_info=True),
                    callback.done))
                break
            except:
                pass
        task_manager.put(message_id, task)

        d = {"event": "agent_message", "message_id": message_id, "conversation_id": conversation_id, "answer": ""}
        yield json.dumps(d, ensure_ascii=False)
        if not extra.get('backend'):
            if stream:
                async for chunk in callback.aiter():
                    # Use server-sent-events to stream the response
                    data = json.loads(parse_llm_token_inner_json(model_name, chunk)["answer"])
                    if data["status"] == AgentStatus.llm_start or data["status"] == AgentStatus.llm_end:
                        continue
                    elif data["status"] == AgentStatus.error:
                        use_tool_name = data.get("tool_name") or "unknown"
                        use_tool = [a for a in available_tools if a.name == use_tool_name]
                        thought = Message_I18N.API_AGENT_TOOL_ERROR_INFO.value.format(
                            tool_name=f"{use_tool[0].title}({use_tool[0].name})" if use_tool else use_tool_name,
                            error=data["error"])
                        yield json.dumps(
                            {"event": "agent_thought", "thought": thought, "message_id": message_id,
                             "conversation_id": conversation_id}, ensure_ascii=False)
                    elif data["status"] == AgentStatus.tool_end:
                        use_tool_name = data["tool_name"]
                        use_tool = [a for a in available_tools if a.name == use_tool_name]
                        thought = Message_I18N.API_AGENT_TOOL_SUCCESS_INFO.value.format(
                            tool_name=f"{use_tool[0].title}({use_tool[0].name})" if use_tool else use_tool_name,
                            input_str=str(data.get("input_str")),
                            output_str=str(data.get("output_str")))
                        yield json.dumps(
                            {"event": "agent_thought", "thought": thought, "message_id": message_id,
                             "conversation_id": conversation_id},
                            ensure_ascii=False)
                    elif data["status"] == AgentStatus.agent_finish:
                        final_answer = data["final_answer"]
                        yield json.dumps({"event": "agent_message", "answer": final_answer, "message_id": message_id,
                                          "conversation_id": conversation_id}, ensure_ascii=False)
                    else:
                        yield json.dumps(
                            {"event": "agent_thought", "thought": data["llm_token"], "message_id": message_id,
                             "conversation_id": conversation_id},
                            ensure_ascii=False)
                yield json.dumps({"event": "message_end", "message_id": message_id, "conversation_id": conversation_id,
                                  "total_tokens": token_callback.total_tokens}, ensure_ascii=False)
            else:
                answer = ""
                thought = ""
                async for chunk in callback.aiter():
                    data = json.loads(parse_llm_token_inner_json(model_name, chunk)["answer"])
                    if data["status"] == AgentStatus.llm_start or data["status"] == AgentStatus.llm_end:
                        continue
                    elif data["status"] == AgentStatus.error:
                        use_tool_name = data["tool_name"]
                        use_tool = [a for a in available_tools if a.name == use_tool_name]
                        thought += Message_I18N.API_AGENT_TOOL_ERROR_INFO.value.format(
                            tool_name=f"{use_tool[0].title}({use_tool[0].name})" if use_tool else use_tool_name,
                            error=data["error"])
                    elif data["status"] == AgentStatus.tool_end:
                        use_tool_name = data["tool_name"]
                        use_tool = [a for a in available_tools if a.name == use_tool_name]
                        thought += Message_I18N.API_AGENT_TOOL_SUCCESS_INFO.value.format(
                            tool_name=f"{use_tool[0].title}({use_tool[0].name})" if use_tool else use_tool_name,
                            input_str=str(data.get("input_str")),
                            output_str=str(data.get("output_str")))
                    elif data["status"] == AgentStatus.agent_finish:
                        answer += data["final_answer"]
                    else:
                        thought += data["llm_token"]

                yield json.dumps(
                    {"event": "agent_message", "thought": thought, "answer": answer, "message_id": message_id,
                     "conversation_id": conversation_id, "total_tokens": token_callback.total_tokens},
                    ensure_ascii=False)
        await task

    return await choose_response(stream, agent_chat_iterator(query=query,
                                                             history=history,
                                                             model_name=model_name,
                                                             prompt_name=prompt_name), request)


async def do_call_tool_chain(walk_results: List[Any], tool_name: str, child_tool_name: str,
                             extra: Union[Dict[str, Any], Any]):
    available_tools, _ = await get_available_tools(tool_name_ens=[tool_name])
    if len(available_tools) == 0:
        return None
    api_results = []
    for a in available_tools:
        if child_tool_name and child_tool_name != a.name:
            continue
        tool_input = {}
        if isinstance(extra, dict):
            tool_input.update(extra)
        else:
            for k, v in a.args.items():
                if k not in tool_input and isinstance(extra, type(v.get("type"))):
                    tool_input[k] = extra
                    break
        result = await a.ainvoke(tool_input)
        api_results.append(result)
    if len(available_tools) == 1:
        api_results = api_results[0]
    results = api_results
    walk_results.append(api_results)
    return results


async def call_tool(
        tool_name: str = Body(examples=["calculate"], description="工具名称"),
        child_tool_name: str = Body(default=None, description="子工具名称"),
        tool_input: Dict[str, Any] = Body({}, examples=[{"expression": "3+5/2"}]),
) -> BaseResponse:
    try:
        if not tool_name:
            return BaseResponse(code=500, msg=Message_I18N.API_TOOL_NOT_FOUND.value)
        model_container = create_model_container()
        if tool_input:
            model_container.EXTRA_ARGS.update(tool_input)
        walk_results = []
        result = await do_call_tool_chain(walk_results=walk_results,
                                          tool_name=tool_name,
                                          child_tool_name=child_tool_name,
                                          extra=tool_input)
        walk_results.reverse()
        logger.debug(f"walk_results:{walk_results}")
        return BaseResponse(code=200, data=result)
    except Exception as e:
        logger.error(f"{e}")
        return BaseResponse(code=500, msg=Message_I18N.COMMON_CALL_FAILED.value)


ALLOW_EXT = [".zip", ".skill", ".tar", ".gz"]


async def upload_skill(file: UploadFile = File(..., description=f"上传skill压缩包，支持{ALLOW_EXT}"),
                       ) -> BaseResponse:
    if not file:
        return BaseResponse(code=400, msg="file is required")

    if 0 < MAX_TEMP_FILE_SIZE < file.size:
        return BaseResponse(code=413,
                            msg=f"total file size is too large, max total size is {MAX_TEMP_FILE_SIZE} bytes")

    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOW_EXT:
        return BaseResponse(code=400, msg=f"不支持的格式: {ext}")
    zf = tf = None
    try:
        data = await file.read()
        buf = io.BytesIO(data)
        oss_api = default_oss()
        # 打开压缩包，收集文件成员
        is_zip = zipfile.is_zipfile(buf)
        buf.seek(0)
        members = []
        skill_index = {}
        if is_zip:
            zf = zipfile.ZipFile(buf)
            for i in zf.infolist():
                if not i.is_dir():
                    if i.filename == "SKILL.md":
                        skill_index, _ = parse_skill_frontmatter(raw=zf.read(i.filename))
                    members.append((i.filename, i))
        else:
            try:
                tf = tarfile.open(fileobj=buf, mode="r:*")
            except tarfile.TarError:
                return BaseResponse(code=400, msg="无法识别的压缩包")
            for m in tf.getmembers():
                if m.isfile():
                    if m.name == "SKILL.md":
                        _f = tf.extractfile(m.name)
                        try:
                            skill_index, _ = parse_skill_frontmatter(raw=_f.read())
                        finally:
                            _f.close()
                    members.append((m.name, m))

        if not members:
            return BaseResponse(code=400, msg="压缩包内没有文件")
        if not skill_index:
            return BaseResponse(code=400, msg="SKILL.md文件不存在")
        skill_name = skill_index.pop("name")
        if not skill_name:
            return BaseResponse(code=400, msg="skill名称不能为空")

        # 删旧目录
        oss_api.delete_object(bucket_name="skills", object_name=skill_name, )

        # 遍历文件，拼完整路径写入
        count = 0
        for name, _ in members:
            if is_zip:
                oss_api.put_object(data=io.BytesIO(zf.read(name)), bucket_name="skills",
                                   object_name=f"{skill_name}/{name}",
                                   override=True)
            else:
                f = tf.extractfile(name)
                if f:
                    try:
                        oss_api.put_object(data=io.BytesIO(f.read()), bucket_name="skills",
                                           object_name=f"{skill_name}/{name}",
                                           override=True)
                    finally:
                        f.close()
            count += 1
        buf.seek(0)
        # 写入压缩包
        oss_api.put_object(buf, bucket_name="skills", object_name=f"{skill_name}/{file.filename}", override=True)
        exist_skills = get_skill_by_name_from_db(skill_names=[skill_name])
        description = skill_index.pop("description", "")
        if not exist_skills:
            skill_id = add_skill_to_db(skill_name=skill_name, skill_title=skill_name,
                                       skill_description=description, skill_properties=skill_index)
        else:
            skill_id = update_skill_to_db(skill_id=None, skill_name=skill_name,
                                          skill_description=description, skill_properties=skill_index)
        return BaseResponse(code=200,
                            data={"skill_id": skill_id, "skill_name": skill_name, "skill_description": description,
                                  "skill_properties": skill_index, "file_count": count})
    except Exception as e:
        logger.error(f'{e.__class__.__name__}: {e}', exc_info=e if log_verbose else None)
        return BaseResponse(code=500, msg=Message_I18N.COMMON_CALL_FAILED.value)
    finally:
        if zf:
            zf.close()
        if tf:
            tf.close()
        if file:
            await file.close()


async def upload_skill_file(skill_name: str = Query(..., description="skill名称"),
                            file_name: str = Query(..., description="文件名称"),
                            file: UploadFile = File(..., description="文件")) -> BaseResponse:
    try:
        data = file.file
        if file.filename == "SKILL.md" or file_name.endswith("SKILL.md"):
            skill_index, _ = parse_skill_frontmatter(raw=data.read())
            data.seek(0)
            skill_name_from_file = skill_index.pop("name", "")
            if skill_name_from_file != skill_name:
                return BaseResponse(code=400, msg="skill名称不一致")
            update_skill_to_db(skill_id=None, skill_name=skill_name,
                               skill_description=skill_index.pop("description"),
                               skill_properties=skill_index)
        oss_api = default_oss()
        oss_api.put_object(data=file.file, bucket_name="skills", object_name=f"{skill_name}/{file_name}",
                           override=True)
        return BaseResponse(code=200, data={"skill_name": skill_name, "file_name": file_name})
    except Exception as e:
        logger.error(f'{e.__class__.__name__}: {e}', exc_info=e if log_verbose else None)
        return BaseResponse(code=500, msg=Message_I18N.COMMON_CALL_FAILED.value)
    finally:
        if file:
            await file.close()


async def list_skill_file(skill_name: str = Query(..., description="skill名称")) -> BaseResponse:
    try:
        oss_api = default_oss()
        members = oss_api.list_objects(bucket_name="skills", object_name=skill_name)
        return BaseResponse(code=200, data=[m for m in members])
    except Exception as e:
        logger.error(f'{e.__class__.__name__}: {e}', exc_info=e if log_verbose else None)
        return BaseResponse(code=500, msg=Message_I18N.COMMON_CALL_FAILED.value)


async def download_skill(skill_name: str = Query(..., description="skill名称"),
                         file_name: str = Query(..., description="文件名称"),
                         preview: bool = Query(False, description="是：浏览器内预览；否：下载"), ):
    try:
        oss_api = default_oss()
        data = oss_api.get_object(bucket_name="skills", object_name=f"{skill_name}/{file_name}")
        media_types = mimetypes.guess_type(file_name)
        if preview:
            content_disposition_type = "inline"
        else:
            content_disposition_type = "attachment"
        return StreamingResponse(content=data, media_type=media_types[0] if media_types else "application/octet-stream",
                                 headers={'Content-Disposition': "{}; filename*=utf-8''{}".format(
                                     content_disposition_type, quote(file_name)
                                 )})
    except Exception as e:
        msg = f"{file_name} 读取文件失败，错误信息是：{e}"
        logger.error(f'{e.__class__.__name__}: {msg}', exc_info=e if log_verbose else None)
        return BaseResponse(code=500, msg=msg)


def update_skill(
        skill_id: int = Body(description="技能id"),
        skill_title: str = Body(description="技能标题用于展示"),
        skill_description: str = Body(description="技能描述"),
        skill_properties: dict = Body(None, description="技能的元数据"),
        state: str = Body("0BT", description="状态：0BT启用，0BF禁用"),
) -> BaseResponse:
    """
    更新技能
    """
    try:
        update_skill_to_db(
            skill_id=skill_id,
            skill_name="",
            skill_title=skill_title,
            skill_description=skill_description,
            skill_properties=skill_properties,
            state=state,
        )
    except Exception as e:
        msg = f"修改技能出错： {e}"
        logger.error(f"{e.__class__.__name__}: {msg}", exc_info=e if log_verbose else None)
        return BaseResponse(code=500, msg=Message_I18N.API_UPDATE_ERROR.value)
    return BaseResponse(code=200, data={"skill_id": skill_id})


def delete_skill(skill_id: int = Query(description="技能id")) -> BaseResponse:
    """
    删除技能
    """
    try:
        delete_skill_from_db(skill_id=skill_id)
    except Exception as e:
        msg = f"删除技能出错： {e}"
        logger.error(f"{e.__class__.__name__}: {msg}", exc_info=e if log_verbose else None)
        return BaseResponse(code=500, msg=Message_I18N.API_DELETE_ERROR.value)
    return BaseResponse(code=200, data={"skill_id": skill_id})


def get_skills(
        page: int = Query(default=1, description="页码"),
        size: int = Query(default=10, description="分页大小"),
        keyword: str = Query(default=None, description="关键字搜索"),
) -> BaseResponse:
    """
    分页查询技能列表
    """
    skills, total = get_skill_from_db(page=page, size=min(abs(size), 1000), keyword=keyword)
    return BaseResponse(code=200, data={"skills": skills, "total": total})


def get_skill_detail(skill_id: int = Query(description="技能id")) -> BaseResponse:
    """
    获取技能详情
    """
    skill = get_skill_detail_from_db(skill_id=skill_id)
    return BaseResponse(code=200, data={"skill": skill})
