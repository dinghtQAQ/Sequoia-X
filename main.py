"""日常入口生成经过研究准入的条件计划；--backfill 保留历史回填。"""

import argparse
import socket
import sys

from dotenv import load_dotenv

from sequoia_x.core.config import get_settings
from sequoia_x.core.logger import get_logger
from sequoia_x.data.engine import DataEngine

load_dotenv()
socket.setdefaulttimeout(10.0)


def main() -> None:
    if "--backfill" not in sys.argv[1:]:
        from sequoia_x.planning.__main__ import main as plan_main

        plan_main(["generate", *sys.argv[1:]])
        return

    parser = argparse.ArgumentParser(description="Sequoia-X 历史回填")
    parser.add_argument("--backfill", action="store_true")
    parser.parse_args()
    try:
        settings = get_settings()
        logger = get_logger(__name__)
        engine = DataEngine(settings)
        logger.info("进入历史回填模式...")
        engine.backfill(engine.get_all_symbols())
        logger.info("历史回填完成；旧缓存须另行核对原始价格和覆盖，不能直接生成已验证计划")
    except Exception:
        get_logger(__name__).exception("历史回填失败")
        sys.exit(1)


if __name__ == "__main__":
    main()
