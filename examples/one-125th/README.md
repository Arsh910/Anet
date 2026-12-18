# 1/125 of a second, taken apart

A 35 mm rangefinder camera comes apart as you scroll, and you follow the light from the lens to the film. You can focus the rangefinder, close the iris and slow the shutter down 100 times along the way.

![The camera coming apart while scrolling](../../ReadmeImages/example-one-125th.webp)

ANet chose the topic, the design and the words, and drew the camera in code. Nothing here was edited by hand.

## The prompt

> think carefullt research and make a amazing , website with 3d scoll animation style , i mean modern website , now i want that it should now look like ai at all , it should look like its build by a professinal team of designer , consistent design , good font , amazing typography , and more , research design , and make me this fast . You can make the website on any topic

| | |
|---|---|
| **Agent** | `code_agent` (Claude Opus 5.5, through a Claude subscription) |
| **Tokens** | 1.5M in total, of which 1.3M were read from cache |

## Open it

Open `index.html` in a browser. There is nothing to install, and it works offline.

To change it, edit the files in `src/` and rebuild (needs Node.js):

```
npm install
npm run build
```

## What's inside

- `index.html`, `assets/style.css`: the page
- `src/camera.js`: the camera model
- `src/main.js`: scrolling, controls and labels
- `assets/app.js`: the built script the page loads
- `assets/still-*.webp`: pictures shown when 3D isn't available
- `garden/`: Constellation Garden, another small piece by ANet, linked from the footer

## Licences

The [Archivo](https://github.com/Omnibus-Type/Archivo) font is under the SIL Open Font License ([text](assets/archivo-LICENSE.txt)). [three.js](https://github.com/mrdoob/three.js) is under the MIT licence ([text](assets/three-LICENSE.txt)).
