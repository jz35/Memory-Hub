from pathlib import Path

from memory_hub.desktop.app import icon_image

if __name__ == '__main__':
    target = Path(__file__).with_name('memory-hub.ico')
    icon_image().save(target, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)])
