#!/usr/bin/python3
"""
ollama_client.py
"""

import json
import os

from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# Import logger
# ---------------------------------------------------------------------------

from logger import get_logger
log = get_logger(__name__)

# ---------------------------------------------------------------------------
# Import errors
# ---------------------------------------------------------------------------

from error import (
    OllamaNotInstalledError,
    OllamaMissingModelNameError,
    OllamaConnectionError,
    OllamaModelNotFoundError,
    OllamaAPICallError,
    OllamaContextOverflowError,
    OllamaEmptyResponseError,
)

try:
    import ollama
except ImportError:
    raise OllamaNotInstalledError()

from helper import extract_text, load_config

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_PROJECT_ROOT        = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_CONFIG_PATH = os.path.join(_PROJECT_ROOT, "configs", "extraction.json")

_DEFAULT_HOST = "http://localhost:11434"
_TEMPERATURE  = 0.1
_NUM_CTX      = 16384  # Ollama's default window is too small for the system prompt plus a multi-page invoice
_CTX_HEADROOM = 1024   # Ollama silently truncates a prompt that doesn't fit; one this close to the window may have been cut

# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class OllamaClient:
    def __init__(
        self,
        host: str | None = None,
        model_name: str | None = None,
    ):
        host       = host or os.getenv("OLLAMA_HOST") or _DEFAULT_HOST
        model_name = model_name or os.getenv("OLLAMA_MODEL_NAME")

        if not model_name:
            log.critical("OLLAMA_MODEL_NAME environment variable is not set.")
            raise OllamaMissingModelNameError()

        self.host       = host
        self.model_name = model_name

        self.client = ollama.Client(host=self.host)
        self._auth()

    # ------------------------------------------------------------------
    # Check the Ollama server is reachable and MODEL_NAME has been pulled
    # ------------------------------------------------------------------

    def _auth(self) -> None:
        try:
            models = self.client.list().models
        except Exception as exc:
            log.critical(f"Could not reach the Ollama server at {self.host!r}: {exc}")
            raise OllamaConnectionError(self.host, str(exc)) from exc

        model_names = [model.model for model in models if model.model]
        # Ollama stores an untagged name such as "qwen3.5" as "qwen3.5:latest".
        wanted = self.model_name if ":" in self.model_name else f"{self.model_name}:latest"
        if wanted not in model_names:
            log.critical(
                f"Ollama model '{self.model_name}' is not available. "
                f"Available models: {model_names}"
            )
            raise OllamaModelNotFoundError(self.model_name, model_names)
        log.info(f"Ollama client initialised with model '{self.model_name}' at {self.host}.")

    # ------------------------------------------------------------------
    # Core LLM call
    # ------------------------------------------------------------------

    def call_llm(
        self,
        prompt: str,
        system_instruction: str,
        document_text: str,
        response_schema: dict,
    ):
        # Document first, instruction last. Ollama uses the schema only to constrain decoding and never
        # shows it to the model, so the schema with its field descriptions is also appended to the
        # user message.
        user_message = (f"{document_text}\n\n{prompt}\n\nResponse schema:\n"
                        f"{json.dumps(response_schema, indent=2, ensure_ascii=False)}")
        log.debug(
            f"Calling Ollama model '{self.model_name}' | system {len(system_instruction):,} chars "
            f"+ user {len(user_message):,} chars | num_ctx {_NUM_CTX:,}"
        )

        try:
            response = self.client.chat(
                model=self.model_name,
                messages=[
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": user_message},
                ],
                format=response_schema,
                think=False,
                options={"temperature": _TEMPERATURE, "num_ctx": _NUM_CTX},
            )
        except Exception as exc:
            log.error(f"Ollama API call failed: {exc}")
            raise OllamaAPICallError(str(exc)) from exc

        used = response.prompt_eval_count or 0
        log.debug(
            f"Ollama answered | prompt tokens evaluated: {used:,} of {_NUM_CTX:,} "
            f"| output tokens: {response.eval_count}"
        )
        if used >= _NUM_CTX - _CTX_HEADROOM:
            log.error(f"Prompt used {used} of {_NUM_CTX} context tokens; it may have been truncated.")
            raise OllamaContextOverflowError(used, _NUM_CTX)
        return response

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def extract_invoice_data(
        self,
        pdf_path: str,
        config_path: str = _DEFAULT_CONFIG_PATH,
    ) -> dict:
        prompt, system_instruction, response_schema, _ = load_config(config_path)

        document_text = extract_text(pdf_path)
        response      = self.call_llm(prompt, system_instruction, document_text, response_schema)
        content       = response.message.content or ""
        log.debug(f"Ollama raw response: {content}")

        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            parsed = None
        if not isinstance(parsed, dict):
            log.error(
                "Ollama returned no structured output. "
                "Check document quality, page count, or model configuration."
            )
            raise OllamaEmptyResponseError()
        return parsed