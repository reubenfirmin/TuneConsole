"""Check the actual painted pixels after a live theme change."""


def check_canvas_recolor(canvas, token):
    assert canvas.evaluate("""async (el, token) => {
        const root = document.documentElement.style;
        const previous = root.getPropertyValue(token);
        const painted = () => {
            const pixels = el.getContext('2d').getImageData(0, 0, el.width, el.height).data;
            for (let i = 0; i < pixels.length; i += 4) {
                if (pixels[i] === 17 && pixels[i+1] === 239 && pixels[i+2] === 113 && pixels[i+3] === 255)
                    return true;
            }
            return false;
        };
        async function changed(expected) {
            const deadline = performance.now() + 3000;
            while (performance.now() < deadline) {
                await new Promise(requestAnimationFrame);
                if (painted() === expected) return true;
            }
            return false;
        }
        try {
            root.setProperty(token, 'rgb(17,239,113)');
            if (!await changed(true)) return false;
        } finally {
            root.setProperty(token, previous);
        }
        return changed(false);
    }""", token)
