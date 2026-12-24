"""Qwen выбирает продолжение из разрешённых вариантов, по одному токену за вызов."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = json.loads((ROOT / "prompts.json").read_text(encoding="utf-8"))
TOOLS = ["lookup", "refund", "certificate", "search", "deny", "support"]
LABELS = [m["content"] for m in CONFIG["first"] if m["role"] == "assistant"]


def prompt(question, history, options):
    if not history:
        return CONFIG["first"] + [dict(role="user", content=question)]
    messages = [dict(role="system", content=CONFIG["next"] + ", ".join(options)),
                dict(role="user", content=question)]
    for step in history:
        messages.append(dict(role="assistant", content=step["decision"]))
        text = f"Tool {step['tool']} returned: {step['result']}"
        messages.append(dict(role="user", content=text))
    return messages


def fingerprint(messages):
    data = json.dumps(messages, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


class Qwen:
    source = "live"

    def __init__(self):
        import torch
        from transformers import AutoTokenizer, AutoModelForCausalLM

        torch.set_num_threads(min(torch.get_num_threads(), 4))
        params = dict(pretrained_model_name_or_path=CONFIG["model"], revision=CONFIG["revision"])
        self.tokenizer = AutoTokenizer.from_pretrained(**params)
        self.model = AutoModelForCausalLM.from_pretrained(**params, use_safetensors=True).eval()

    def predict(self, messages, options):
        import torch

        labels = LABELS if options == TOOLS else options
        ids = [self.tokenizer.encode(x, add_special_tokens=False)[0] for x in labels]
        if len(set(ids)) != len(options):
            raise ValueError("Первые токены вариантов должны различаться")
        inputs = self.tokenizer.apply_chat_template(messages, return_tensors="pt",
                                                    add_generation_prompt=True)
        with torch.inference_mode():
            output = self.model(input_ids=inputs, use_cache=False, logits_to_keep=1)
        scores = output.logits[0, -1, ids]
        return options[scores.argmax().item()], inputs.shape[-1] + 1

    def generate(self, question, excerpt):
        import torch

        messages = [
            dict(role="system", content="Ответь на вопрос одной или несколькими полными "
                 "строками из справки. Скопируй их дословно без заголовка и пояснений."),
            dict(role="user", content=f"Вопрос: {question}\nСправка:\n{excerpt}")
        ]
        ids = self.tokenizer.apply_chat_template(messages, return_tensors="pt",
                                                 add_generation_prompt=True)
        with torch.inference_mode():
            output = self.model.generate(ids, max_new_tokens=96, do_sample=False,
                                         attention_mask=torch.ones_like(ids),
                                         pad_token_id=self.tokenizer.eos_token_id)
        new = output[0, ids.shape[1]:]
        return self.tokenizer.decode(new, skip_special_tokens=True), output.shape[1]


class Replay:
    """Только для eval. Ключ зависит от всей переписки с моделью и списка действий."""
    source = "replay"

    def __init__(self):
        self.items = json.loads((ROOT / "eval/decisions.json").read_text(encoding="utf-8"))

    def predict(self, messages, options):
        key = fingerprint(messages)
        if key not in self.items:
            raise ValueError(f"Нет сохранённого вызова {key}. Нужна живая модель.")
        return self.items[key]
