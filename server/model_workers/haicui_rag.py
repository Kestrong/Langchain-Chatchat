import json
import logging
import re
from typing import List, Dict, Literal

import requests
from fastchat import conversation as conv
from fastchat.conversation import Conversation

from configs import logger
from server.db.repository import get_assistant_simple_from_db, get_model_metadata_from_db
from server.model_workers import ApiChatParams, ApiModelWorker


class HaiCuiRAGWorker(ApiModelWorker):

    def __init__(
            self,
            *,
            model_names: List[str] = ["haicuirag-api"],
            controller_addr: str = None,
            worker_addr: str = None,
            version: Literal["v1"] = "v1",
            **kwargs,
    ):
        kwargs.update(model_names=model_names, controller_addr=controller_addr, worker_addr=worker_addr)
        super().__init__(**kwargs)
        self.version = version

    def do_chat(self, params: ApiChatParams) -> Dict:
        params = params.load_config(self.model_names[0])
        content = params.messages[-1].get('content')
        contentObj = params.extra or {}
        contentObj['question'] = content
        assistant_id = contentObj.get('assistant_id')
        assistant = None
        if assistant_id and assistant_id >= 0:
            assistant = get_assistant_simple_from_db(assistant_id)
        model_config = {}
        if assistant:
            model_config = assistant.get('model_config') or {}
            for k, v in (model_config.get('extra') or {}).items():
                if k not in contentObj:
                    contentObj[k] = v
        uri = model_config.get('api_proxy', params.api_proxy)
        chat_id = model_config.get("chat_id") or params.role_meta.get('chat_id', '')
        uri = uri.format(chat_id=chat_id)
        api_key = model_config.get('api_key') or params.api_key
        # 构建请求头
        headers = {
            "Authorization": f'Bearer {api_key}',
            "Content-Type": "application/json"
        }
        # 构建请求数据
        safety_enabled = model_config.get('safety_enabled', params.role_meta.get("safety_enabled", False))
        safety_check_interval = model_config.get('safety_check_interval') or params.role_meta.get(
            "safety_check_interval") or 15
        metadata_condition = model_config.get('metadata_condition') or params.role_meta.get("metadata_condition")
        user = model_config.get('user') or params.role_meta.get("user")
        stream = True
        query = contentObj.get('question', '')
        token_info = contentObj.get('token_info')
        final_user = user or token_info.get('userId') or '1'
        # 构建完整请求数据
        payload = {
            "question": query,
            "stream": stream,
            "user_id": final_user,
            "safety_enabled": safety_enabled,
            "safety_check_interval": safety_check_interval,
        }
        if contentObj.get('conversation_id'):
            payload["session_id"] = contentObj.get('conversation_id')
        if metadata_condition:
            payload["metadata_condition"] = metadata_condition

        mark = f'###[{self.model_names[0]}]###'
        text = ''
        origin_text = ''
        grouped_docs = {}
        try:
            if logger.isEnabledFor(logging.DEBUG):
                logger.debug(f"请求haicuirag-api接口参数: {payload}")
            timeout = model_config.get("timeout") or params.role_meta.get("timeout", 30)
            # 发送POST请求
            with requests.post(uri, headers=headers, json=payload, stream=stream, timeout=timeout,
                               verify=False) as response:
                if response.status_code != 200:
                    logger.error(f"请求失败，状态码: {response.status_code}, 响应: {response.text}")
                    response.raise_for_status()
                for chunk in response.iter_lines():
                    if chunk is None or len(chunk) == 0:
                        continue
                    try:
                        chunk = chunk.decode('utf-8')
                    except BaseException:
                        pass
                    logger.debug(f"接收到流式响应: {chunk}")
                    if chunk.startswith('data:'):
                        json_str = chunk[5:].strip()
                        try:
                            json_data = json.loads(json_str).get("data")
                            if json_data is None or json_data == True or str(json_data).lower() == 'true':
                                continue
                            message_id = json_data.get("id")
                            session_id = json_data.get("session_id")
                            reference = json_data.get("reference") or {}
                            docs = reference.get("doc_aggs") or []
                            chunks = reference.get("chunks") or []
                            for doc in docs:
                                key = doc.get('doc_id')
                                if key not in grouped_docs:
                                    grouped_docs[key] = {
                                        "filename": doc.get('doc_name'),
                                        "knowledge_base_name": "",
                                        "url": doc.get('document_url'),
                                        "page_content": []
                                    }
                            for doc_chunk in chunks:
                                doc_id = doc_chunk.get('document_id')
                                if doc_id not in grouped_docs:
                                    continue
                                grouped_docs[doc_id]["page_content"].append(doc_chunk.get('content'))
                            answer = json_data.get("answer") or ""
                            answer = re.sub(r' ?##\d+\$\$', '', answer)
                            if answer.startswith(origin_text):
                                sub_answer = answer[len(origin_text):]
                            else:
                                sub_answer = answer
                            origin_text += sub_answer
                            inner_json = {"conversation_id": session_id, "message_id": message_id, "answer": sub_answer}
                            text += mark + json.dumps(inner_json, ensure_ascii=False) + mark
                            yield {"error_code": 0, "text": text}
                        except json.JSONDecodeError:
                            pass
                if grouped_docs:
                    text += mark + json.dumps({"docs": list(grouped_docs.values())}, ensure_ascii=False) + mark
                    yield {"error_code": 0, "text": text}
        except Exception as e:
            logger.error(f"调用haicuirag-api接口异常: {e}")
            if text == '':
                model_label = (get_model_metadata_from_db(self.model_names[0]).get(self.model_names[0], {})
                               .get('label', 'haicuirag-api'))
                yield {"error_code": 0,
                       "text": mark + json.dumps({"error_info": str(e), "answer": f"调用{model_label}失败。"}) + mark}
            else:
                yield {"error_code": 0, "text": text + mark + json.dumps({"error_info": str(e), "answer": ""}) + mark}

    def get_embeddings(self, params):
        print("get_embedding")
        print(params)

    def make_conv_template(self, conv_template: str = None, model_path: str = None) -> Conversation:
        return conv.Conversation(
            name=self.model_names[0],
            system_message="",
            messages=[],
            roles=["user", "assistant", "system"],
            sep="\n### ",
            stop_str="###",
        )

    def format_online_llm(self):
        return False
