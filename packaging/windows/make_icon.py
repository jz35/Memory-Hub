from pathlib import Path

from memory_hub.desktop.app import icon_image

if __name__ == '__main__':
    target = Path(__file__).with_name('memory-hub.ico')
    icon_image(256).save(target, sizes=[(n, n) for n in (16, 20, 24, 32, 40, 48, 64, 96, 128, 256)])
