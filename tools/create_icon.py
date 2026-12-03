from pathlib import Path

from PIL import Image


def main():
    root = Path(__file__).resolve().parents[1]
    with Image.open(root / "assets" / "app-icon.png") as image:
        image.convert("RGBA").save(root / "assets" / "app-icon.ico", format="ICO",
                                   sizes=[(size, size) for size in (16, 24, 32, 48, 64, 128, 256)])
        wizard = Image.new("RGB", (164, 314), "#f4f6f5")
        mark = image.convert("RGBA").resize((124, 124), Image.Resampling.LANCZOS)
        wizard.paste(mark, (20, 78), mark)
        wizard.save(root / "assets" / "install-wizard.bmp")
        image.resize((128, 128), Image.Resampling.LANCZOS).save(root / "assets" / "app-icon-preview.png")
        web_assets = root / "web" / "assets"
        web_assets.mkdir(exist_ok=True)
        image.resize((128, 128), Image.Resampling.LANCZOS).save(web_assets / "app-icon.png")
        (web_assets / "app-icon.ico").write_bytes((root / "assets" / "app-icon.ico").read_bytes())
    print("Created assets/app-icon.ico (16, 24, 32, 48, 64, 128, 256 px)")


if __name__ == "__main__":
    main()
