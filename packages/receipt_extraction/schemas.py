"""Application receipt contract and the original items-only benchmark contract."""

from typing import NotRequired, TypedDict

ITEM_FIELDS = {"description", "quantity", "unit_price", "line_total", "sub_items"}
CATEGORY_IDS = ("groceries", "dining", "transport", "shopping", "household", "health", "education", "other")


class ReceiptItem(TypedDict):
    description: str | None
    quantity: str | None
    unit_price: str | None
    line_total: str | None
    sub_items: list["ReceiptItem"]
    category: NotRequired[str]


class Receipt(TypedDict):
    merchant: NotRequired[str | None]
    category: NotRequired[str]
    items: list[ReceiptItem]
    total: str | None


def item_schema(depth=3, *, include_metadata=False):
    if depth < 0 or depth > 8:
        raise ValueError("Subitem schema depth must be between 0 and 8")
    children = ({"type": "array", "items": item_schema(depth - 1, include_metadata=include_metadata)} if depth else
                {"type": "array", "items": {"type": "object"}, "maxItems": 0})
    fields = ITEM_FIELDS | ({"category"} if include_metadata else set())
    return {
        "type": "object",
        "properties": {
            **{key: {"anyOf": [{"type": "string"}, {"type": "null"}]}
               for key in sorted(ITEM_FIELDS - {"sub_items"})},
            "sub_items": children,
            **({"category": {"type": "string", "enum": list(CATEGORY_IDS)}} if include_metadata else {}),
        },
        "required": sorted(fields),
        "additionalProperties": False,
    }


def receipt_schema(depth=3, *, include_metadata=False):
    """Opt into application fields; benchmarks retain their original targets by default."""
    metadata = {"merchant": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                "category": {"type": "string", "enum": list(CATEGORY_IDS)}} if include_metadata else {}
    return {
        "type": "object",
        "properties": {**metadata, "items": {"type": "array", "items": item_schema(depth, include_metadata=include_metadata)},
                       "total": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
        "required": ["merchant", "category", "items", "total"] if include_metadata else ["items", "total"],
        "additionalProperties": False,
    }
