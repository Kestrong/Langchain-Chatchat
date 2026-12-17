import asyncio
import json
import uuid
from typing import AsyncIterable
from typing import List, Optional, Dict

from fastapi import Body
from fastapi.concurrency import run_in_threadpool
from langchain.callbacks import AsyncIteratorCallbackHandler
from langchain.chains import LLMChain
from langchain.docstore.document import Document
from langchain.prompts.chat import ChatPromptTemplate
from langchain.text_splitter import RecursiveCharacterTextSplitter
from langchain.utilities.bing_search import BingSearchAPIWrapper
from langchain.utilities.duckduckgo_search import DuckDuckGoSearchAPIWrapper
from markdownify import markdownify
from starlette.requests import Request
from strsimpy.normalized_levenshtein import NormalizedLevenshtein

from configs import (BING_SEARCH_URL, BING_SUBSCRIPTION_KEY, METAPHOR_API_KEY,
                     LLM_MODELS, SEARCH_ENGINE_TOP_K, TEMPERATURE, OVERLAP_SIZE, TOP_P, HISTORY_LEN)
from server.callback_handler.conversation_callback_handler import ConversationCallbackHandler
from server.callback_handler.task_callback_handler import TaskCallbackHandler
from server.callback_handler.token_callback_handler import TokenCallbackHandler
from server.chat.chat import process_extra, input_extra
from server.chat.chat_type import ChatType
from server.chat.task_manager import task_manager
from server.chat.utils import History, un_format_online_llm_model, parse_llm_token_inner_json, \
    choose_response, unify_chat_files, get_tiktoken_num, has_input_memory_key
from server.db.repository import add_message_to_db
from server.memory.conversation_db_buffer_memory import ConversationBufferDBMemory
from server.memory.conversation_window_buffer_memory import ConversationBufferWindowMemory
from server.memory.message_i18n import Message_I18N
from server.utils import BaseResponse, get_prompt_template
from server.utils import wrap_done, get_ChatOpenAI


def bing_search(text, result_len=SEARCH_ENGINE_TOP_K, **kwargs):
    if not (BING_SEARCH_URL and BING_SUBSCRIPTION_KEY):
        return [{"snippet": "please set BING_SUBSCRIPTION_KEY and BING_SEARCH_URL in os ENV",
                 "title": "env info is not found",
                 "link": "https://python.langchain.com/en/latest/modules/agents/tools/examples/bing_search.html"}]
    search = BingSearchAPIWrapper(bing_subscription_key=BING_SUBSCRIPTION_KEY,
                                  bing_search_url=BING_SEARCH_URL)
    return search.results(text, result_len)


def duckduckgo_search(text, result_len=SEARCH_ENGINE_TOP_K, **kwargs):
    search = DuckDuckGoSearchAPIWrapper()
    return search.results(text, result_len)


def metaphor_search(
        text: str,
        result_len: int = SEARCH_ENGINE_TOP_K,
        split_result: bool = False,
        chunk_size: int = 500,
        chunk_overlap: int = OVERLAP_SIZE,
) -> List[Dict]:
    from metaphor_python import Metaphor

    if not METAPHOR_API_KEY:
        return []

    client = Metaphor(METAPHOR_API_KEY)
    search = client.search(text, num_results=result_len, use_autoprompt=True)
    contents = search.get_contents().contents
    for x in contents:
        x.extract = markdownify(x.extract)

    # metaphor 返回的内容都是长文本，需要分词再检索
    if split_result:
        docs = [Document(page_content=x.extract,
                         metadata={"link": x.url, "title": x.title})
                for x in contents]
        text_splitter = RecursiveCharacterTextSplitter(["\n\n", "\n", ".", " "],
                                                       chunk_size=chunk_size,
                                                       chunk_overlap=chunk_overlap)
        splitted_docs = text_splitter.split_documents(docs)

        # 将切分好的文档放入临时向量库，重新筛选出TOP_K个文档
        if len(splitted_docs) > result_len:
            normal = NormalizedLevenshtein()
            for x in splitted_docs:
                x.metadata["score"] = normal.similarity(text, x.page_content)
            splitted_docs.sort(key=lambda x: x.metadata["score"], reverse=True)
            splitted_docs = splitted_docs[:result_len]

        docs = [{"snippet": x.page_content,
                 "link": x.metadata["link"],
                 "title": x.metadata["title"]}
                for x in splitted_docs]
    else:
        docs = [{"snippet": x.extract,
                 "link": x.url,
                 "title": x.title}
                for x in contents]

    return docs


SEARCH_ENGINES = {"bing": bing_search,
                  "duckduckgo": duckduckgo_search,
                  "metaphor": metaphor_search,
                  }


def search_result2docs(search_results):
    docs = []
    for result in search_results:
        doc = Document(page_content=result["snippet"] if "snippet" in result.keys() else "",
                       metadata={"source": result["link"] if "link" in result.keys() else "",
                                 "filename": result["title"] if "title" in result.keys() else ""})
        docs.append(doc)
    return docs


async def lookup_search_engine(
        query: str,
        search_engine_name: str,
        top_k: int = SEARCH_ENGINE_TOP_K,
        split_result: bool = False,
):
    search_engine = SEARCH_ENGINES[search_engine_name]
    results = await run_in_threadpool(search_engine, query, result_len=top_k, split_result=split_result)
    docs = search_result2docs(results)
    return docs


async def search_engine_chat(query: str = Body(..., description="用户输入", examples=["你好"]),
                             tag: str = Body(default="", description="会话标签"),
                             assistant_id: int = Body(-1, description="助手ID"),
                             knowledge_id: str = Body("", description="临时知识库ID"),
                             extra: dict = Body({}, description="额外的属性"),
                             conversation_id: str = Body("", description="对话框ID"),
                             message_id: str = Body("", description="消息ID"),
                             search_engine_name: str = Body(..., description="搜索引擎名称", examples=["duckduckgo"]),
                             top_k: int = Body(SEARCH_ENGINE_TOP_K, description="检索结果数量"),
                             history_len: int = Body(-1, description="从数据库中取历史消息的数量"),
                             history: List[History] = Body([],
                                                           description="历史对话",
                                                           examples=[[
                                                               {"role": "user",
                                                                "content": "我们来玩成语接龙，我先来，生龙活虎"},
                                                               {"role": "assistant",
                                                                "content": "虎头虎脑"}]]
                                                           ),
                             stream: bool = Body(False, description="流式输出"),
                             model_name: str = Body(LLM_MODELS[0], description="LLM 模型名称。"),
                             temperature: float = Body(TEMPERATURE, description="LLM 采样温度", ge=0.0, le=1.0),
                             max_tokens: Optional[int] = Body(None,
                                                              description="限制LLM生成Token数量，默认None代表模型最大值"),
                             top_p: float = Body(TOP_P, description="LLM 核采样。勿与temperature同时设置", gt=0.0,
                                                 lt=1.0),
                             prompt_name: str = Body("default",
                                                     description="使用的prompt模板名称(在configs/prompt_config.py中配置)"),
                             split_result: bool = Body(False,
                                                       description="是否对搜索结果进行拆分（主要用于metaphor搜索引擎）"),
                             store_message: bool = Body(True, description="是否保存消息到数据库"),
                             request: Request = None
                             ):
    if search_engine_name not in SEARCH_ENGINES.keys():
        return BaseResponse(code=500, msg=Message_I18N.API_SEARCHENGINE_NOT_SUPPORT.value.format(
            search_engine_name=search_engine_name))

    if search_engine_name == "bing" and not BING_SUBSCRIPTION_KEY:
        return BaseResponse(code=500, msg=f"要使用Bing搜索引擎，需要设置 `BING_SUBSCRIPTION_KEY`")
    un_format = un_format_online_llm_model(model_name)
    chat_type = ChatType.SEARCH_ENGINE_CHAT.value

    history = [History.from_data(h) for h in history]
    if not message_id:
        message_id = uuid.uuid4().hex
    if not conversation_id:
        conversation_id = uuid.uuid4().hex
    chat_files = unify_chat_files(third_party_files=extra.pop('files', []), knowledge_id=knowledge_id, request=request)

    async def search_engine_chat_iterator(query: str,
                                          search_engine_name: str,
                                          top_k: int,
                                          history: Optional[List[History]],
                                          model_name: str = LLM_MODELS[0],
                                          prompt_name: str = prompt_name,
                                          ) -> AsyncIterable[str]:
        nonlocal max_tokens
        callback = AsyncIteratorCallbackHandler()
        if isinstance(max_tokens, int) and max_tokens <= 0:
            max_tokens = None

        callbacks = []
        realtime_token_save = extra.get("realtime_token_save", False)
        add_message_to_db(chat_type=chat_type, query=query, tag=tag, message_id=message_id,
                          response='' if realtime_token_save else None,
                          conversation_id=conversation_id, store=store_message, assistant_id=assistant_id,
                          metadata={'chat_files': chat_files} if chat_files else {}, )
        conversation_callback = ConversationCallbackHandler(model_name=model_name, conversation_id=conversation_id,
                                                            message_id=message_id, query=query, chat_type=chat_type,
                                                            stream=stream, realtime_token_save=realtime_token_save, )
        task_callback = TaskCallbackHandler(conversation_id=conversation_id, message_id=message_id)
        token_callback = TokenCallbackHandler(model_name=model_name, message_id=message_id)
        callbacks.extend([conversation_callback, task_callback, token_callback])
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
        model = get_ChatOpenAI(
            model_name=model_name,
            temperature=temperature,
            max_tokens=max_tokens,
            callbacks=[callback],
            top_p=top_p,
            enable_thinking=extra.get("enable_thinking"),
            extra_body={"extra": extra} if un_format else None,
        )

        docs = await lookup_search_engine(query, search_engine_name, top_k, split_result=split_result)
        context = ""
        source_documents = []
        exist_file = []
        for inum, doc in enumerate(docs):
            context += doc.page_content + "\n"
            filename = doc.metadata["filename"]
            if filename not in exist_file:
                source_documents.append({"filename": filename, "url": doc.metadata["source"]})
                exist_file.append(filename)
        conversation_callback.docs = source_documents

        prompt_template = get_prompt_template(chat_type, prompt_name)
        in_tuple = History(role="user", content=query, chat_files=chat_files).get_content_tuple(
            format_openai=not un_format)
        input_content, image_urls, input_len, _ = in_tuple
        input_template = History(role="user", content=prompt_template, ).to_msg_template(format_openai=not un_format,
                                                                                         image_urls=image_urls)
        prompt_length = input_len + get_tiktoken_num(prompt_template + context + str(new_extra))
        if history:  # 优先使用前端传入的历史消息
            if isinstance(history[-1].content, str) and history[-1].content == query:
                history = history[:-1]
            memory = ConversationBufferWindowMemory(model_name=model_name,
                                                    message_limit=max(HISTORY_LEN * 2, len(history) if history else 0),
                                                    prompt_length=prompt_length)
            memory.return_messages = not has_input_memory_key(input_template.input_variables, memory.memory_variables)
            for h in history:
                if h.role in ["user", "human"]:
                    memory.chat_memory.add_user_message(h.to_msg_tuple(format_openai=not un_format)[1])
                else:
                    memory.chat_memory.add_ai_message(h.content)
            chat_prompt = ChatPromptTemplate.from_messages(memory.buffer + [input_template])
        elif conversation_id and history_len > 0:  # 前端要求从数据库取历史消息
            # 根据conversation_id 获取message 列表进而拼凑 memory
            memory = ConversationBufferDBMemory(conversation_id=conversation_id, model_name=model_name,
                                                prompt_length=prompt_length, message_limit=history_len, )
            memory.return_messages = not has_input_memory_key(input_template.input_variables, memory.memory_variables)
            chat_prompt = ChatPromptTemplate.from_messages(memory.buffer + [input_template])
        else:
            chat_prompt = ChatPromptTemplate.from_messages([input_template])
            memory = ConversationBufferWindowMemory(model_name=model_name, return_messages=False, message_limit=0,
                                                    prompt_length=prompt_length)
        memory.input_key = "input"
        chain = LLMChain(prompt=chat_prompt, llm=model, memory=memory)

        # Begin a task that runs in the background.
        task = asyncio.create_task(wrap_done(
            chain.acall({"context": context, "input": query, "extra": new_extra},
                        callbacks=callbacks), callback.done),
        )

        task_manager.put(message_id, task)

        d = {"event": "message", "message_id": message_id, "conversation_id": conversation_id, "answer": ""}
        yield json.dumps(d, ensure_ascii=False)
        if not extra.get('backend'):
            if stream:
                async for token in callback.aiter():
                    # Use server-sent-events to stream the response
                    d.update(parse_llm_token_inner_json(model_name, token))
                    yield json.dumps(d, ensure_ascii=False)
                yield json.dumps({"event": "message_end", "message_id": message_id, "conversation_id": conversation_id,
                                  "docs": source_documents, "total_tokens": token_callback.total_tokens},
                                 ensure_ascii=False)
            else:
                answer = ""
                async for token in callback.aiter():
                    answer += str(token)
                d.update(parse_llm_token_inner_json(model_name, answer))
                d["docs"] = source_documents
                d["total_tokens"] = token_callback.total_tokens
                yield json.dumps(d, ensure_ascii=False)
        await task

    return await choose_response(stream, search_engine_chat_iterator(query=query,
                                                                     search_engine_name=search_engine_name,
                                                                     top_k=top_k,
                                                                     history=history,
                                                                     model_name=model_name,
                                                                     prompt_name=prompt_name), request)
