# Compare pictures

`adapt compare` shows what changed between two pictures, for example before and after you change your app.
It works on files on your computer. It needs no phone and never changes your pictures.

```text
adapt compare before.png after.png
adapt compare old-pictures new-pictures --output changes
```

The second command compares two folders. Pictures with the same name are compared with each other, so two runs of
[`adapt desktop test`](desktop-test.md) compare size by size. `overview.png` is left out.

ADAPT prints how much of each picture changed and where, the largest change first. With `--output` it also saves
each changed picture before and after, side by side, with red outlines around the changes.

Clocks, signal levels and other live data differ in every picture. Leave such an area out with
`--ignore X1,Y1,X2,Y2`, measured in pixels from the top left corner. You can repeat it. In a folder it applies to
every picture. Very faint differences are not counted. A list that scrolled counts as changed all over.

Pictures can be PNG or JPEG. Comparing needs Pillow, included in `adapt-adb[mcp]`.

| Result | Meaning | Exit code |
|---|---|---|
| `same` | Nothing visible changed. | 0 |
| `different` | A picture changed, has another size, or is in only one of the folders. | 1 |
| `refused` | ADAPT could not compare the pictures. | 2 |
