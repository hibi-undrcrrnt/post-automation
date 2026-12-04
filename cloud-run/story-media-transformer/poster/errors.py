"""投稿ジョブで使う例外。"""

from __future__ import annotations


class PostError(RuntimeError):
    """投稿されていないと断定できる失敗。出し直してよい。"""


class AmbiguousPostError(RuntimeError):
    """投稿されたかどうか分からない失敗。

    二重投稿を避けるため自動では出し直さず、人が投稿先を確認する。
    """
