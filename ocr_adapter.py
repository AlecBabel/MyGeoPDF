"""Run the QPIP-installed Tesseract engine in a bounded OCR subprocess."""
import argparse
import sys

TSV_HEADER = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
    "left\ttop\twidth\theight\tconf\ttext"
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tessdata-dir", required=True)
    parser.add_argument("--list-langs", action="store_true")
    parser.add_argument("--image")
    parser.add_argument("--lang", default="eng")
    parser.add_argument("--psm", type=int, default=11)
    parser.add_argument("--tsv", action="store_true")
    args = parser.parse_args()

    from tesserocr import PyTessBaseAPI, get_languages
    if args.list_langs:
        _, languages = get_languages(args.tessdata_dir)
        output = "\n".join(languages) + "\n"
    else:
        if not args.image:
            parser.error("--image is required for OCR")
        with PyTessBaseAPI(path=args.tessdata_dir, lang=args.lang, psm=args.psm) as api:
            api.SetImageFile(args.image)
            if args.tsv:
                output = api.GetTSVText(0)
                if not output.startswith("level\t"):
                    output = TSV_HEADER + "\n" + output
            else:
                output = api.GetUTF8Text()
    sys.stdout.buffer.write(output.encode("utf-8"))


if __name__ == "__main__":
    main()
