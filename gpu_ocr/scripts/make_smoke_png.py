from PIL import Image, ImageDraw

im = Image.new("RGB", (400, 80), "white")
ImageDraw.Draw(im).text((10, 25), "FIR No. 901/2021 District", fill="black")
im.save("/tmp/ocr_smoke.png")
print("wrote /tmp/ocr_smoke.png")
