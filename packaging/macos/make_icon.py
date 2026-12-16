from pathlib import Path

from memory_hub.desktop.app import icon_image

if __name__ == '__main__':
    # Pillow writes a complete ICNS family; render the shared vector geometry at 1024px.
    target = Path(__file__).with_name('memory-hub.icns')
    icon_image(1024).save(target, format='ICNS')
