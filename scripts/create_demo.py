"""Write two small, entirely synthetic grids for the README walkthrough."""

from pathlib import Path

HEADER = """ncols 7
nrows 3
xllcorner 0
yllcorner 0
cellsize 1
NODATA_value -9999
"""
# The first three columns drain to a two-cell loop. The remaining cells
# drain east. Three arrows enter the single inactive cell, then return.
FLOW = """1 1 16 2 2 2 4
128 64 32 1 1 1 256
64 64 64 128 128 128 64
"""
MASK = """1 1 1 1 1 1 1
1 1 1 1 0 1 1
1 1 1 1 1 1 1
"""


def create_demo(directory):
    directory.mkdir(parents=True, exist_ok=True)
    paths = (directory / "flow.asc", directory / "mask.asc")
    if any(path.exists() for path in paths):
        raise FileExistsError("Demo grids already exist. Choose a new directory.")
    for path, rows in zip(paths, (FLOW, MASK)):
        with path.open("x", encoding="ascii") as stream:
            stream.write(HEADER + rows)
    return paths


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path,
                        default=Path(__file__).resolve().parents[1] / "dist" / "demo")
    args = parser.parse_args()
    try:
        for raster in create_demo(args.output_dir):
            print(raster)
    except OSError as error:
        parser.error(str(error))
