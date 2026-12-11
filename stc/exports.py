import io
import json
import re
import zipfile

from .corpus import PLATFORMS


def campaign_zip(campaign):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("campaign.json", json.dumps(campaign, indent=2, ensure_ascii=False))
        for platform, output in campaign["outputs"].items():
            if platform not in PLATFORMS:
                continue
            archive.writestr(platform + ".txt", output["text"])
            if output.get("segments"):
                archive.writestr(platform + "-thread.json", json.dumps(output["segments"], indent=2))
        for asset in campaign["assets"]:
            filename = re.sub(r"[^A-Za-z0-9._-]", "_", asset["filename"].rsplit("/", 1)[-1])
            archive.writestr("assets/" + filename, asset["svg"])
        archive.writestr("evidence.json", json.dumps(campaign["evidence"], indent=2))
        archive.writestr("README.txt", f"Status: {campaign.get('status', 'unknown')}. Review all claims and media before external publication. SVG carousel templates must be converted to a platform-supported raster format. The included demo uses a mock publishing adapter.\n")
    return stream.getvalue()
