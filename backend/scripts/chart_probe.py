"""Rasterize a labeled chart, then run real OCR and optional grounded QA."""
import asyncio
import sys
import pymupdf
from app.multimodal.vision import LocalVisionClient, MultimodalInput


def chart():
    with pymupdf.open() as doc:
        page = doc.new_page(width=600, height=250)
        for y, name, value in [(75, "North", 42), (175, "South", 25)]:
            page.draw_rect((210, y-22, 210+value*8, y+5), fill=(0.1, 0.5, 0.8))
            page.insert_text((24, y), f"{name}  {value}", fontsize=30)
        return MultimodalInput("sales.png", page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes(), "image/png")


async def main():
    client = LocalVisionClient()
    image = chart()
    result = await client.ocr(image)
    print(result.text, len(result.regions), flush=True)
    assert all(token in result.text for token in ["North", "42", "South", "25"])
    if "--qa" in sys.argv:
        qa = await client.chart_qa(image, "Which region had higher sales? Give its name and value.")
        print(qa)
        assert "North" in qa.answer and "42" in qa.answer and qa.values


if __name__ == "__main__":
    asyncio.run(main())
