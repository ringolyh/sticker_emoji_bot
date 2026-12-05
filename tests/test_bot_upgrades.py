"""
Self-verification tests for All-in-One Sticker Bot upgrades:
  1. Smart WhatsApp pack splitting (counts: 2, 3, 30, 31, 32, 61, etc.)
  2. .wastickers ZIP structure validation (flat ZIP, 96x96 <=50KB tray.png,
     512x512 static <=100KB & animated <=500KB WebP, TGS rendering, static/animated separation)
  3. Local BFS edge flood-fill background removal on a synthetic white-background JPEG
     with enclosed interior white regions (outer white removed, interior white intact)
  4. Threads URL regex parsing & schema-resilient JSON walker with OP self-reply chain
  5. Lazy-import verification & TTL session store & TG regular video sticker conversion
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestSmartPackSplitting(unittest.TestCase):
    def test_required_counts(self) -> None:
        from modules import wa_converter

        self.assertEqual(wa_converter.plan_pack_chunks(0), [])
        self.assertEqual(wa_converter.plan_pack_chunks(1), [1])
        self.assertEqual(wa_converter.plan_pack_chunks(2), [2])
        self.assertEqual(wa_converter.plan_pack_chunks(3), [3])
        self.assertEqual(wa_converter.plan_pack_chunks(30), [30])
        self.assertEqual(wa_converter.plan_pack_chunks(31), [28, 3])
        self.assertEqual(wa_converter.plan_pack_chunks(32), [29, 3])
        self.assertEqual(wa_converter.plan_pack_chunks(33), [30, 3])
        self.assertEqual(wa_converter.plan_pack_chunks(60), [30, 30])
        self.assertEqual(wa_converter.plan_pack_chunks(61), [30, 28, 3])
        self.assertEqual(wa_converter.plan_pack_chunks(62), [30, 29, 3])

    def test_invariants_across_range(self) -> None:
        from modules import wa_converter

        for n in range(3, 155):
            chunks = wa_converter.plan_pack_chunks(n)
            self.assertEqual(sum(chunks), n, f"Sum mismatch for n={n}: {chunks}")
            for c in chunks:
                self.assertGreaterEqual(c, 3, f"Chunk < 3 for n={n}: {chunks}")
                self.assertLessEqual(c, 30, f"Chunk > 30 for n={n}: {chunks}")

    def test_pad_to_minimum(self) -> None:
        from modules import wa_converter

        self.assertEqual(wa_converter.pad_to_minimum(["a"]), ["a", "a", "a"])
        self.assertEqual(wa_converter.pad_to_minimum(["a", "b"]), ["a", "b", "a"])
        self.assertEqual(wa_converter.pad_to_minimum(["a", "b", "c"]), ["a", "b", "c"])


class TestWastickersPackagingAndConversion(unittest.TestCase):
    def _create_sample_image(self, path: Path, color: tuple[int, int, int, int], size=(600, 400)) -> Path:
        img = Image.new("RGBA", size, color)
        draw = ImageDraw.Draw(img)
        draw.ellipse((40, 40, size[0] - 40, size[1] - 40), fill=(255, 220, 80, 255))
        img.save(path, "PNG")
        img.close()
        return path

    def _create_sample_webm(self, path: Path) -> Path:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "color=c=blue@0.7:s=320x240:d=1.2:r=20,format=yuva420p",
                "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-auto-alt-ref", "0",
                str(path),
            ],
            check=True,
        )
        return path

    def _create_sample_tgs(self, path: Path) -> Path:
        # Minimal valid Lottie animation: red circle sliding horizontally
        lottie = {
            "v": "5.7.4",
            "fr": 30,
            "ip": 0,
            "op": 30,
            "w": 512,
            "h": 512,
            "nm": "test",
            "ddd": 0,
            "assets": [],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 4,
                    "nm": "Circle",
                    "sr": 1,
                    "ks": {
                        "o": {"a": 0, "k": 100},
                        "r": {"a": 0, "k": 0},
                        "p": {
                            "a": 1,
                            "k": [
                                {"t": 0, "s": [160, 256, 0], "e": [352, 256, 0]},
                                {"t": 30, "s": [352, 256, 0]},
                            ],
                        },
                        "a": {"a": 0, "k": [0, 0, 0]},
                        "s": {"a": 0, "k": [100, 100, 100]},
                    },
                    "ao": 0,
                    "shapes": [
                        {
                            "ty": "el",
                            "p": {"a": 0, "k": [0, 0]},
                            "s": {"a": 0, "k": [160, 160]},
                        },
                        {
                            "ty": "fl",
                            "c": {"a": 0, "k": [0.9, 0.2, 0.2, 1]},
                            "o": {"a": 0, "k": 100},
                        },
                    ],
                    "ip": 0,
                    "op": 30,
                    "st": 0,
                }
            ],
        }
        raw = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
        path.write_bytes(gzip.compress(raw))
        return path

    def _assert_valid_wastickers(self, zip_path: Path, expected_count: int, expect_animated: bool) -> None:
        self.assertTrue(zip_path.exists())
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            # Strictly flat ZIP: no subdirectories
            for name in names:
                self.assertNotIn("/", name, f"Nested path found in .wastickers: {name}")

            self.assertIn("title.txt", names)
            self.assertIn("author.txt", names)
            self.assertIn("tray.png", names)

            # Validate tray.png: 96x96 PNG <= 50KB
            tray_bytes = zf.read("tray.png")
            self.assertLessEqual(len(tray_bytes), 50 * 1024)
            with tempfile.NamedTemporaryFile(suffix=".png") as tf:
                tf.write(tray_bytes)
                tf.flush()
                with Image.open(tf.name) as tray_im:
                    self.assertEqual(tray_im.format, "PNG")
                    self.assertEqual(tray_im.size, (96, 96))

            # Validate sequential sticker files 01.webp..NN.webp
            expected_stickers = [f"{i:02d}.webp" for i in range(1, expected_count + 1)]
            for sname in expected_stickers:
                self.assertIn(sname, names)
                sbytes = zf.read(sname)
                cap = 500 * 1024 if expect_animated else 100 * 1024
                self.assertLessEqual(len(sbytes), cap, f"{sname} exceeded {cap} bytes")
                with tempfile.NamedTemporaryFile(suffix=".webp") as sf:
                    sf.write(sbytes)
                    sf.flush()
                    with Image.open(sf.name) as sim:
                        self.assertEqual(sim.format, "WEBP")
                        self.assertEqual(sim.size, (512, 512))
                        if expect_animated:
                            self.assertTrue(getattr(sim, "is_animated", False))

    def test_mixed_static_animated_and_tgs_wastickers(self) -> None:
        from modules import wa_converter

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            out_dir = td_path / "out"
            out_dir.mkdir()

            wa_items = []
            # 3 static stickers
            for i in range(3):
                src = self._create_sample_image(
                    td_path / f"img_{i}.png", (40 + i * 50, 120, 200, 255)
                )
                wa_items.append(
                    wa_converter.convert_static_to_wa_webp(src, td_path / f"st_{i}.webp")
                )

            # 1 webm animated sticker + 1 tgs animated sticker (2 total -> padded to 3)
            webm_src = self._create_sample_webm(td_path / "anim.webm")
            wa_items.append(
                wa_converter.convert_video_to_wa_webp(webm_src, td_path / "an_0.webp")
            )
            tgs_src = self._create_sample_tgs(td_path / "anim.tgs")
            wa_items.append(
                wa_converter.convert_tgs_to_wa_webp(tgs_src, td_path / "an_1.webp")
            )

            packs = wa_converter.build_wastickers_packs(
                wa_items,
                output_dir=out_dir,
                base_title="Mixed Pack",
                author="test_author",
                pad_short_packs=True,
            )
            self.assertEqual(len(packs), 2)

            static_pack = next(p for p in packs if not p.is_animated)
            anim_pack = next(p for p in packs if p.is_animated)

            self.assertIn("(Static)", static_pack.title)
            self.assertIn("(Animated)", anim_pack.title)
            self.assertIsNone(static_pack.padded_from)
            self.assertEqual(anim_pack.padded_from, 2)
            self.assertEqual(anim_pack.sticker_count, 3)

            self._assert_valid_wastickers(static_pack.path, 3, expect_animated=False)
            self._assert_valid_wastickers(anim_pack.path, 3, expect_animated=True)


class TestBackgroundRemoval(unittest.TestCase):
    def test_floodfill_removes_outer_white_preserves_interior_white_on_jpeg(self) -> None:
        from modules import bg_remover

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            jpg_path = td_path / "character.jpg"
            out_path = td_path / "sticker.png"

            # Synthetic 400x400 white-background JPEG:
            # - Outer background: pure white (255, 255, 255)
            # - Character ring: thick dark navy outline (20, 30, 80) from (90,90) to (310,310)
            # - Interior character face/belly: pure white (255, 255, 255) from (135,135) to (265,265)
            img = Image.new("RGB", (400, 400), (255, 255, 255))
            draw = ImageDraw.Draw(img)
            draw.ellipse((80, 80, 320, 320), fill=(20, 30, 80))
            draw.ellipse((135, 135, 265, 265), fill=(255, 255, 255))
            # Save with JPEG compression (quality=85) to introduce realistic JPEG artifacts
            img.save(jpg_path, "JPEG", quality=85)
            img.close()

            res = bg_remover.process_image_for_sticker(
                jpg_path, out_path, canvas_size=512, mode="local"
            )
            self.assertEqual(res.used_mode, "local")
            self.assertFalse(res.skipped_already_transparent)

            with Image.open(out_path) as out_im:
                self.assertEqual(out_im.size, (512, 512))
                rgba = out_im.convert("RGBA")
                # All 4 outer corners MUST be fully transparent
                for cx, cy in [(0, 0), (511, 0), (0, 511), (511, 511)]:
                    self.assertEqual(rgba.getpixel((cx, cy))[3], 0, f"Corner {(cx, cy)} not transparent")

                # Exact center (256, 256) is inside the enclosed white interior -> MUST remain opaque & white!
                cr, cg, cb, ca = rgba.getpixel((256, 256))
                self.assertEqual(ca, 255, "Interior white region was wrongly erased!")
                self.assertGreater(cr, 235)
                self.assertGreater(cg, 235)
                self.assertGreater(cb, 235)

                # Character dark ring (~120px from center) should be opaque
                rr, rg, rb, ra = rgba.getpixel((256, 80))
                self.assertGreater(ra, 200)

                # Verify auto-crop scaled character up to fill ~92% of 512 canvas (4% margin each side)
                bbox = rgba.getbbox()
                self.assertIsNotNone(bbox)
                bw = bbox[2] - bbox[0]
                bh = bbox[3] - bbox[1]
                self.assertGreaterEqual(bw, 450)
                self.assertGreaterEqual(bh, 450)
                rgba.close()

    def test_smart_alpha_skips_bg_removal_and_api_fallback(self) -> None:
        from modules import bg_remover

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            trans_png = td_path / "already_alpha.png"
            out_png = td_path / "out_alpha.png"

            im = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
            draw = ImageDraw.Draw(im)
            draw.rectangle((100, 100, 200, 200), fill=(255, 255, 255, 255))
            im.save(trans_png, "PNG")
            im.close()

            res = bg_remover.process_image_for_sticker(
                trans_png, out_png, canvas_size=100, mode="local"
            )
            self.assertTrue(res.skipped_already_transparent)
            with Image.open(out_png) as out_im:
                self.assertEqual(out_im.size, (100, 100))
                self.assertEqual(out_im.convert("RGBA").getpixel((50, 50))[3], 255)

            # Verify API mode falls back gracefully when REMOVE_BG_API_KEY is missing
            opaque_jpg = td_path / "opaque.jpg"
            im2 = Image.new("RGB", (200, 200), (255, 255, 255))
            ImageDraw.Draw(im2).ellipse((50, 50, 150, 150), fill=(220, 40, 40))
            im2.save(opaque_jpg, "JPEG")
            im2.close()

            with mock.patch.dict(os.environ, {"REMOVE_BG_API_KEY": ""}, clear=False):
                res2 = bg_remover.process_image_for_sticker(
                    opaque_jpg, td_path / "fallback.png", canvas_size=512, mode="api"
                )
                self.assertEqual(res2.used_mode, "local")
                self.assertIsNotNone(res2.fallback_notice)


class TestThreadsScraper(unittest.TestCase):
    def test_url_regex_parsing(self) -> None:
        from modules import threads_scraper

        cases = [
            (
                "睇下呢個貼圖 https://www.threads.net/@artist_hk/post/C9AbCdEf123?xmt=AQGz123",
                "https://www.threads.net/@artist_hk/post/C9AbCdEf123?xmt=AQGz123",
                ("artist_hk", "C9AbCdEf123"),
            ),
            (
                "https://www.threads.com/@user.name/post/DBxyz_99/",
                "https://www.threads.com/@user.name/post/DBxyz_99/",
                ("user.name", "DBxyz_99"),
            ),
            (
                "https://threads.net/t/C8ShortLink?igsh=abc",
                "https://threads.net/t/C8ShortLink?igsh=abc",
                (None, "C8ShortLink"),
            ),
            (
                "https://m.threads.com/@mobile_user/post/M12345)",
                "https://m.threads.com/@mobile_user/post/M12345",
                ("mobile_user", "M12345"),
            ),
        ]
        for text, expected_url, expected_parsed in cases:
            extracted = threads_scraper.extract_threads_url(text)
            self.assertEqual(extracted, expected_url)
            self.assertEqual(threads_scraper.parse_threads_url(extracted), expected_parsed)

        self.assertIsNone(threads_scraper.extract_threads_url("https://t.me/addstickers/MyPack"))

    def test_json_walker_carousel_op_self_reply_and_dedup(self) -> None:
        from modules import threads_scraper

        mock_payload = {
            "require": [
                [
                    "ScheduledServerJS",
                    "handle",
                    None,
                    [
                        {
                            "__bbox": {
                                "RelayPrefetchedStreamCache": {
                                    "data": {
                                        "containing_thread": {
                                            "thread_items": [
                                                {
                                                    "post": {
                                                        "pk": "1001",
                                                        "code": "C9ROOT123",
                                                        "user": {"username": "artist_hk"},
                                                        "caption": {"text": "新貼圖試整！"},
                                                        "carousel_media": [
                                                            {
                                                                "pk": "m_1",
                                                                "image_versions2": {
                                                                    "candidates": [
                                                                        {
                                                                            "url": "https://cdn.example.com/img1_low.jpg?sig=1",
                                                                            "width": 320,
                                                                            "height": 320,
                                                                        },
                                                                        {
                                                                            "url": "https://cdn.example.com/img1_hi.jpg?sig=2",
                                                                            "width": 1080,
                                                                            "height": 1080,
                                                                        },
                                                                    ]
                                                                },
                                                            },
                                                            {
                                                                "pk": "m_2",
                                                                "image_versions2": {
                                                                    "candidates": [
                                                                        {
                                                                            "url": "https://cdn.example.com/img2_hi.jpg?sig=a",
                                                                            "width": 1024,
                                                                            "height": 1024,
                                                                        }
                                                                    ]
                                                                },
                                                            },
                                                        ],
                                                    }
                                                },
                                                # OP self-reply with a video
                                                {
                                                    "post": {
                                                        "pk": "1002",
                                                        "code": "C9REPLY_OP",
                                                        "user": {"username": "artist_hk"},
                                                        "video_versions": [
                                                            {
                                                                "url": "https://cdn.example.com/vid_sd.mp4?sig=1",
                                                                "width": 480,
                                                                "height": 480,
                                                            },
                                                            {
                                                                "url": "https://cdn.example.com/vid_hd.mp4?sig=2",
                                                                "width": 1080,
                                                                "height": 1080,
                                                            },
                                                        ],
                                                        "image_versions2": {
                                                            "candidates": [
                                                                {
                                                                    "url": "https://cdn.example.com/vid_thumb.jpg",
                                                                    "width": 1080,
                                                                    "height": 1080,
                                                                }
                                                            ]
                                                        },
                                                    }
                                                },
                                            ]
                                        },
                                        "reply_threads": [
                                            {
                                                "thread_items": [
                                                    # Other user comment -> MUST be ignored!
                                                    {
                                                        "post": {
                                                            "pk": "2001",
                                                            "code": "C9OTHER",
                                                            "user": {"username": "random_commenter"},
                                                            "image_versions2": {
                                                                "candidates": [
                                                                    {
                                                                        "url": "https://cdn.example.com/commenter.jpg",
                                                                        "width": 1080,
                                                                        "height": 1080,
                                                                    }
                                                                ]
                                                            },
                                                        }
                                                    },
                                                    # OP second self-reply with duplicate img1_hi + 1 new image
                                                    {
                                                        "post": {
                                                            "pk": "1003",
                                                            "code": "C9REPLY_OP2",
                                                            "user": {"username": "ARTIST_HK"},
                                                            "carousel_media": [
                                                                {
                                                                    "pk": "m_1_dup",
                                                                    "image_versions2": {
                                                                        "candidates": [
                                                                            {
                                                                                "url": "https://cdn.example.com/img1_hi.jpg?sig=DIFFERENT",
                                                                                "width": 1080,
                                                                                "height": 1080,
                                                                            }
                                                                        ]
                                                                    },
                                                                },
                                                                {
                                                                    "pk": "m_3",
                                                                    "image_versions2": {
                                                                        "candidates": [
                                                                            {
                                                                                "url": "https://cdn.example.com/img3.jpg",
                                                                                "width": 900,
                                                                                "height": 900,
                                                                            }
                                                                        ]
                                                                    },
                                                                },
                                                            ],
                                                        }
                                                    },
                                                ]
                                            }
                                        ],
                                    }
                                }
                            }
                        }
                    ],
                ]
            ]
        }

        html_doc = (
            "<html><head></head><body>"
            f'<script type="application/json">{json.dumps(mock_payload)}</script>'
            "</body></html>"
        )
        res = threads_scraper.parse_threads_html(
            html_doc,
            target_url="https://www.threads.net/@artist_hk/post/C9ROOT123",
            target_code="C9ROOT123",
            hint_username="artist_hk",
        )

        self.assertEqual(res.op_username, "artist_hk")
        self.assertEqual(res.main_post_count, 2)
        self.assertEqual(res.self_reply_count, 2)
        self.assertEqual(len(res.items), 4)
        self.assertEqual(res.image_count, 3)
        self.assertEqual(res.video_count, 1)

        urls = [it.url for it in res.items]
        self.assertIn("https://cdn.example.com/img1_hi.jpg?sig=2", urls)
        self.assertIn("https://cdn.example.com/img2_hi.jpg?sig=a", urls)
        self.assertIn("https://cdn.example.com/vid_hd.mp4?sig=2", urls)
        self.assertIn("https://cdn.example.com/img3.jpg", urls)
        self.assertNotIn("https://cdn.example.com/commenter.jpg", urls)
        self.assertNotIn("https://cdn.example.com/img1_low.jpg?sig=1", urls)

    def test_share_url_detection_and_strip_query_params(self) -> None:
        import main
        from modules import threads_scraper

        share_cases = [
            "https://www.threads.com/share/AbCdEf123?hpir=1&http_ref=xyz",
            "https://threads.net/share/ZyXw987/",
        ]
        for url in share_cases:
            self.assertEqual(threads_scraper.extract_threads_url(url), url)
            self.assertEqual(main.extract_threads_url_light(url), url)
            self.assertTrue(threads_scraper.is_share_or_short_url(url))
            parsed = threads_scraper.parse_threads_url(url)
            self.assertIsNotNone(parsed)
            self.assertIsNone(parsed[0])

        dirty = "https://www.threads.com/@chebbychebs/post/DdJVWGplKaZ?hpir=1&http_ref=eyJ0cyI6MX0="
        self.assertEqual(
            threads_scraper.strip_query_params(dirty),
            "https://www.threads.com/@chebbychebs/post/DdJVWGplKaZ",
        )
        self.assertEqual(
            threads_scraper.strip_query_params("https://www.threads.com/@u/post/CODE/embed/?foo=bar"),
            "https://www.threads.com/@u/post/CODE",
        )

    def test_layer1_embed_reply_inline_stickers_and_photo_filtering(self) -> None:
        from modules import threads_scraper

        reply_embed_html = """
        <html><body>
          <div class="Embed">
            <div class="OuterContainer OuterContainerFollowButton">
              <div class="AvatarContainer">
                <img class="img" alt="janawong7" src="https://scontent.cdninstagram.com/v/t51.2885-19/parent_s150x150.jpg?profile_pic=1" />
              </div>
              <img class="InlineSticker" src="https://media4.giphy.com/media/v1.abc/ParentStickerId/200.gif" />
            </div>
            <div class="OuterContainer OuterContainerFull OuterContainerFollowButton">
              <div class="AvatarContainer">
                <img class="img" alt="chebbychebs" src="https://scontent.cdninstagram.com/v/t51.2885-19/3578_n.jpg?stp=dst-jpg_s150x150_tt6" />
              </div>
              <img class="InlineSticker" src="https://media2.giphy.com/media/v1.tok1/StickerAAA/200.gif" />
              <img class="InlineSticker" src="https://media3.giphy.com/media/v1.tok2/StickerAAA/200.gif" />
              <img class="InlineSticker" src="https://media1.giphy.com/media/v1.tok3/StickerBBB/200.gif" />
              <img class="icon" src="https://static.cdninstagram.com/rsrc.php/v4/icon.png" />
            </div>
          </div>
        </body></html>
        """
        res = threads_scraper.parse_threads_embed_html(
            reply_embed_html,
            target_url="https://www.threads.com/@chebbychebs/post/DdJVWGplKaZ",
            target_code="DdJVWGplKaZ",
            hint_username="chebbychebs",
        )
        self.assertEqual(res.op_username, "chebbychebs")
        self.assertEqual(len(res.items), 2)
        urls = [it.url for it in res.items]
        self.assertIn("https://media2.giphy.com/media/v1.tok1/StickerAAA/200.gif", urls)
        self.assertIn("https://media1.giphy.com/media/v1.tok3/StickerBBB/200.gif", urls)
        # Parent post sticker & avatars/icons must NOT leak in
        self.assertNotIn("ParentStickerId", "".join(urls))
        self.assertNotIn("s150x150", "".join(urls))

        photo_video_embed_html = """
        <html><body>
          <div class="OuterContainer OuterContainerFull">
            <div class="AvatarContainer">
              <img class="img" alt="photo_op" src="https://scontent.cdninstagram.com/v/t51.82787-19/avatar.jpg" />
            </div>
            <img width="32" height="32" src="https://scontent.cdninstagram.com/tiny_badge.png" />
            <div class="SoloMediaContainer">
              <img class="img" srcset="https://scontent.cdninstagram.com/v/t51.82787-15/pic_640.jpg 640w, https://scontent.cdninstagram.com/v/t51.82787-15/pic_1080.jpg 1080w" src="https://scontent.cdninstagram.com/v/t51.82787-15/pic_640.jpg" />
            </div>
            <video poster="https://scontent.cdninstagram.com/v/t51.82787-15/poster.jpg">
              <source src="https://scontent.cdninstagram.com/v/t50.2886-16/clip.mp4?efg=1" type="video/mp4" />
            </video>
          </div>
        </body></html>
        """
        res2 = threads_scraper.parse_threads_embed_html(
            photo_video_embed_html,
            target_url="https://www.threads.com/@photo_op/post/P123",
            target_code="P123",
            hint_username="photo_op",
        )
        self.assertEqual(len(res2.items), 2)
        self.assertEqual(res2.video_count, 1)
        self.assertEqual(res2.image_count, 1)
        self.assertEqual(res2.items[0].url, "https://scontent.cdninstagram.com/v/t50.2886-16/clip.mp4?efg=1")
        self.assertEqual(res2.items[1].url, "https://scontent.cdninstagram.com/v/t51.82787-15/pic_1080.jpg")

    def test_layer2_reply_code_lock_and_inline_stickers(self) -> None:
        from modules import threads_scraper

        payload = {
            "require": [
                [
                    "S", "h", None,
                    [
                        {
                            "__bbox": {
                                "result": {
                                    "data": {
                                        "media": {
                                            "pk": "999",
                                            "code": "DdJVWGplKaZ",
                                            "user": {"username": "chebbychebs"},
                                            "image_versions2": {"candidates": []},
                                            "video_versions": None,
                                            "text_post_app_info": {
                                                "text_fragments": {
                                                    "fragments": [
                                                        {
                                                            "fragment_type": "inline_sticker",
                                                            "inline_sticker_fragment": {
                                                                "sticker_id": "be36MRlS7z67wedeJA",
                                                                "sticker_url": "https://media2.giphy.com/media/v1.Y2lk/be36MRlS7z67wedeJA/200.gif",
                                                            },
                                                        },
                                                        {
                                                            "fragment_type": "inline_sticker",
                                                            "inline_sticker_fragment": {
                                                                "sticker_id": "be36MRlS7z67wedeJA",
                                                                "sticker_url": "https://media0.giphy.com/media/v1.Other/be36MRlS7z67wedeJA/200.gif",
                                                            },
                                                        },
                                                    ]
                                                }
                                            },
                                        },
                                        "other_post": {
                                            "pk": "111",
                                            "code": "PARENT_CODE",
                                            "user": {"username": "janawong7"},
                                            "image_versions2": {
                                                "candidates": [
                                                    {"url": "https://scontent.cdninstagram.com/parent.jpg", "width": 1080, "height": 1080}
                                                ]
                                            },
                                        },
                                    }
                                }
                            }
                        }
                    ],
                ]
            ]
        }
        html_doc = f'<script type="application/json">{json.dumps(payload)}</script>'
        res = threads_scraper.parse_threads_html(
            html_doc,
            target_url="https://www.threads.com/@chebbychebs/post/DdJVWGplKaZ",
            target_code="DdJVWGplKaZ",
            hint_username="chebbychebs",
        )
        self.assertEqual(res.op_username, "chebbychebs")
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.items[0].media_type, "video")
        self.assertIn("be36MRlS7z67wedeJA", res.items[0].url)

    def test_layer3_debug_log_on_empty_layers(self) -> None:
        from modules import threads_scraper

        class DummyResp:
            def __init__(self, status_code=200, url="https://www.threads.com/@u/post/XYZ", text="<html><body>empty</body></html>"):
                self.status_code = status_code
                self.url = url
                self.text = text

        class DummySession:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def get(self, url, **kwargs):
                return DummyResp(url=url)

        with mock.patch.object(threads_scraper, "_create_session", return_value=DummySession()):
            with self.assertLogs("sticker_bot.threads_scraper", level="WARNING") as cm:
                res = threads_scraper.scrape_threads_post("https://www.threads.com/@u/post/XYZ?hpir=1")
                self.assertEqual(len(res.items), 0)
            joined = "\n".join(cm.output)
            self.assertIn("embed[0]", joined)
            self.assertIn("standard[0]", joined)
            self.assertIn("html_len", joined)
            self.assertIn("login_wall", joined)

    def test_inline_sticker_webp_and_gif_extraction(self) -> None:
        from modules import threads_scraper

        payload = {
            "require": [
                [
                    "RelayPrefetchedStreamCache",
                    "next",
                    [],
                    {
                        "thread_items": [
                            {
                                "post": {
                                    "pk": "555",
                                    "code": "STICKER123",
                                    "user": {
                                        "username": "sticker_op",
                                        "profile_pic_url": "https://scontent.cdninstagram.com/v/t51.2885-19/op_s150x150.jpg?profile_pic=1",
                                    },
                                    "caption": {"text": "自存貼圖"},
                                    "media_entities": [
                                        {
                                            "id": "me_1",
                                            "webp_url": "https://scontent.cdninstagram.com/v/t51.82787-15/sticker_a.webp",
                                            "width": 512,
                                            "height": 512,
                                        }
                                    ],
                                    "text_post_app_info": {
                                        "text_fragments": {
                                            "fragments": [
                                                {
                                                    "fragment_type": "emoji",
                                                    "id": "em_2",
                                                    "emoji_url": "https://media2.giphy.com/media/v1.tok/GifB/200.gif",
                                                }
                                            ]
                                        }
                                    },
                                    "quoted_post": {
                                        "pk": "666",
                                        "code": "QUOTE999",
                                        "sticker_url": "https://scontent.cdninstagram.com/v/t51.82787-15/quoted_sticker.webp",
                                    },
                                }
                            }
                        ]
                    },
                ]
            ]
        }
        mock_html = (
            '<html><head><script type="application/json">'
            f"{json.dumps(payload)}"
            "</script></head><body></body></html>"
        )
        res = threads_scraper.parse_threads_html(
            mock_html,
            target_url="https://www.threads.com/@sticker_op/post/STICKER123",
            target_code="STICKER123",
            hint_username="sticker_op",
        )
        self.assertEqual(res.op_username, "sticker_op")
        self.assertEqual(len(res.items), 2)
        self.assertEqual(
            res.items[0].url,
            "https://scontent.cdninstagram.com/v/t51.82787-15/sticker_a.webp",
        )
        self.assertEqual(res.items[0].media_type, "image")
        self.assertEqual(
            res.items[1].url,
            "https://media2.giphy.com/media/v1.tok/GifB/200.gif",
        )
        self.assertEqual(res.items[1].media_type, "video")
        joined_urls = "\n".join(it.url for it in res.items)
        self.assertNotIn("op_s150x150", joined_urls)
        self.assertNotIn("quoted_sticker.webp", joined_urls)

        embed_html = """
        <html><body>
          <div class="OuterContainer OuterContainerFull">
            <div class="AvatarContainer">
              <img class="img" alt="sticker_op" src="https://scontent.cdninstagram.com/v/t51.2885-19/av_s150x150.jpg?profile_pic=1" />
            </div>
            <img class="sticker" src="https://scontent.cdninstagram.com/v/t51.82787-15/embed_s1.webp" />
            <img src="https://media1.tenor.com/m/demo/anim_s2.gif" />
          </div>
        </body></html>
        """
        emb = threads_scraper.parse_threads_embed_html(
            embed_html,
            target_url="https://www.threads.com/@sticker_op/post/STICKER123",
            target_code="STICKER123",
            hint_username="sticker_op",
        )
        self.assertEqual(len(emb.items), 2)
        self.assertEqual(
            emb.items[0].url,
            "https://scontent.cdninstagram.com/v/t51.82787-15/embed_s1.webp",
        )
        self.assertEqual(emb.items[0].media_type, "image")
        self.assertEqual(
            emb.items[1].url,
            "https://media1.tenor.com/m/demo/anim_s2.gif",
        )
        self.assertEqual(emb.items[1].media_type, "video")
        self.assertNotIn("av_s150x150", "\n".join(it.url for it in emb.items))


class TestSheetSplitter(unittest.TestCase):
    def test_synthetic_5x8_40_grid_with_floating_dots_and_interior_white(self) -> None:
        from modules import sheet_splitter

        cols, rows = 5, 8
        cell_w, cell_h = 130, 140
        gap_x, gap_y = 30, 34
        margin = 40
        width = margin * 2 + cols * cell_w + (cols - 1) * gap_x
        height = margin * 2 + rows * cell_h + (rows - 1) * gap_y

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            sheet_path = td_path / "sheet_5x8.jpg"
            out_dir = td_path / "sliced"

            img = Image.new("RGB", (width, height), (255, 255, 255))
            draw = ImageDraw.Draw(img)
            for r in range(rows):
                for c in range(cols):
                    cx = margin + c * (cell_w + gap_x)
                    cy = margin + r * (cell_h + gap_y)
                    # Detached floating dots above the head (separated by 8px white gap)
                    color = (
                        35 + (c * 40) % 180,
                        45 + (r * 25) % 160,
                        180 - (c * 25) % 120,
                    )
                    draw.rectangle((cx + 42, cy + 2, cx + 50, cy + 10), fill=color)
                    draw.rectangle((cx + 76, cy + 2, cx + 84, cy + 10), fill=color)
                    # Character body with enclosed white interior
                    draw.ellipse((cx + 15, cy + 20, cx + 115, cy + 128), fill=color)
                    draw.ellipse((cx + 40, cy + 48, cx + 90, cy + 100), fill=(255, 255, 255))

            img.save(sheet_path, "JPEG", quality=90)
            img.close()

            det = sheet_splitter.detect_sprite_sheet(sheet_path)
            self.assertTrue(det.is_grid)
            self.assertEqual(det.rows, 8)
            self.assertEqual(det.cols, 5)
            self.assertEqual(len(det.boxes), 40)

            sliced = sheet_splitter.slice_sheet_to_dir(
                sheet_path, out_dir, detection=det, canvas_size=512
            )
            self.assertEqual(len(sliced), 40)

            for p in sliced:
                self.assertTrue(p.exists())
                with Image.open(p) as im:
                    self.assertEqual(im.size, (512, 512))
                    rgba = im.convert("RGBA")
                    # Outer corners must be transparent
                    for kx, ky in ((0, 0), (511, 0), (0, 511), (511, 511)):
                        self.assertEqual(rgba.getpixel((kx, ky))[3], 0)
                    # Enclosed white interior must stay opaque & white
                    cr, cg, cb, ca = rgba.getpixel((256, 280))
                    self.assertEqual(ca, 255)
                    self.assertGreater(cr, 225)
                    self.assertGreater(cg, 225)
                    self.assertGreater(cb, 225)
                    # Detached floating dots above head must stay inside sliced cell
                    bbox = rgba.getbbox()
                    self.assertIsNotNone(bbox)
                    top_strip = rgba.crop((bbox[0], bbox[1], bbox[2], bbox[1] + 24))
                    self.assertIsNotNone(top_strip.getbbox())
                    top_strip.close()
                    rgba.close()

    def test_dark_2x2_grid_and_single_image(self) -> None:
        from modules import sheet_splitter

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            dark_path = td_path / "dark_2x2.png"
            im = Image.new("RGB", (360, 360), (0, 0, 0))
            draw = ImageDraw.Draw(im)
            for r in range(2):
                for c in range(2):
                    x0 = 30 + c * 170
                    y0 = 30 + r * 170
                    draw.ellipse((x0, y0, x0 + 120, y0 + 120), fill=(250, 210, 60))
            im.save(dark_path, "PNG")
            im.close()

            det = sheet_splitter.detect_sprite_sheet(dark_path)
            self.assertTrue(det.is_grid)
            self.assertEqual(len(det.boxes), 4)

            single_path = td_path / "single.png"
            im2 = Image.new("RGB", (300, 300), (255, 255, 255))
            ImageDraw.Draw(im2).ellipse((50, 50, 250, 250), fill=(40, 140, 220))
            im2.save(single_path, "PNG")
            im2.close()

            det_single = sheet_splitter.detect_sprite_sheet(single_path)
            self.assertFalse(det_single.is_grid)
            self.assertEqual(len(det_single.boxes), 1)


class TestAnimator(unittest.TestCase):
    def _make_character_png(self, path: Path) -> Path:
        im = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.ellipse((24, 24, 232, 232), fill=(245, 95, 115, 255))
        draw.ellipse((78, 84, 114, 120), fill=(255, 255, 255, 255))
        draw.ellipse((142, 84, 178, 120), fill=(255, 255, 255, 255))
        im.save(path, "PNG")
        im.close()
        return path

    def test_animate_modes_tg_emoji_sticker_and_wa(self) -> None:
        import converter
        from modules import animator

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            src_png = self._make_character_png(td_path / "char.png")

            for mode in ("wiggle", "bounce", "pulse"):
                emoji_webm = td_path / f"emoji_{mode}.webm"
                res = animator.animate_to_tg_emoji(src_png, emoji_webm, mode=mode)
                self.assertTrue(res.ok, f"Issues for {mode}: {res.issues}")
                self.assertEqual((res.width, res.height), (100, 100))
                self.assertLessEqual(res.size_bytes, 64 * 1024)
                self.assertIsNotNone(res.duration)
                self.assertGreaterEqual(res.duration, 0.85)
                self.assertLessEqual(res.duration, 1.15)
                info = converter.probe_video(emoji_webm)
                self.assertEqual(info["codec"], "vp9")
                self.assertFalse(info["has_audio"])

                # Decode first frame using libvpx-vp9 to verify alpha channel survived
                frame0 = td_path / f"f0_{mode}.png"
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-v", "error",
                        "-c:v", "libvpx-vp9", "-i", str(emoji_webm),
                        "-vframes", "1", str(frame0),
                    ],
                    check=True,
                )
                with Image.open(frame0) as f_im:
                    rgba = f_im.convert("RGBA")
                    self.assertEqual(rgba.getpixel((0, 0))[3], 0)
                    self.assertGreater(rgba.getpixel((50, 50))[3], 200)
                    rgba.close()

            sticker_webm = td_path / "sticker_wiggle.webm"
            st_res = animator.animate_to_tg_sticker(src_png, sticker_webm, mode="wiggle")
            self.assertTrue(st_res.ok)
            self.assertEqual((st_res.width, st_res.height), (512, 512))
            self.assertLessEqual(st_res.size_bytes, 256 * 1024)
            self.assertFalse(converter.probe_video(sticker_webm)["has_audio"])

            wa_webp = td_path / "wa_bounce.webp"
            wa_res = animator.animate_to_wa_webp(src_png, wa_webp, mode="bounce")
            self.assertTrue(wa_res.is_animated)
            self.assertLessEqual(wa_res.size_bytes, 500 * 1024)
            with Image.open(wa_webp) as w_im:
                self.assertEqual(w_im.size, (512, 512))
                self.assertTrue(getattr(w_im, "is_animated", False))
                self.assertEqual(getattr(w_im, "n_frames", 0), 14)
                self.assertEqual(w_im.convert("RGBA").getpixel((0, 0))[3], 0)


class TestSelector(unittest.TestCase):
    def test_parse_selection_and_range_edge_cases(self) -> None:
        from modules import selector

        r_range = selector.parse_selection("1-29", 30)
        self.assertEqual(r_range.action, "select")
        self.assertEqual(r_range.indices, list(range(1, 30)))

        r_combo = selector.parse_selection("1-15, 18，20-29", 30)
        self.assertEqual(
            r_combo.indices, list(range(1, 16)) + [18] + list(range(20, 30))
        )

        self.assertEqual(
            selector.parse_range_input("1-3 5 7-9", 10), [1, 2, 3, 5, 7, 8, 9]
        )
        self.assertEqual(
            selector.parse_range_input("１－３，５", 10), [1, 2, 3, 5]
        )
        self.assertEqual(
            selector.parse_range_input("5, 1-3, 2, 5", 10), [5, 1, 2, 3]
        )

        r_all_en = selector.parse_selection("all", 12)
        r_all_zh = selector.parse_selection("全部", 12)
        self.assertEqual(r_all_en.action, "select")
        self.assertEqual(r_all_en.indices, list(range(1, 13)))
        self.assertEqual(r_all_zh.indices, list(range(1, 13)))

        r_cancel_en = selector.parse_selection("cancel", 12)
        r_cancel_zh = selector.parse_selection("取消", 12)
        self.assertEqual(r_cancel_en.action, "cancel")
        self.assertEqual(r_cancel_en.indices, [])
        self.assertEqual(r_cancel_zh.action, "cancel")

        self.assertEqual(
            selector.format_index_summary([1, 2, 3, 5, 7, 8, 9]), "1-3, 5, 7-9"
        )

        for bad in ("0", "1-31", "10-5", "abc"):
            with self.assertRaises(selector.SelectionParseError):
                selector.parse_selection(bad, 30)

    def test_generate_contact_sheets_65_items_two_pages(self) -> None:
        from modules import selector

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            src_dir = td_path / "src"
            out_dir = td_path / "sheets"
            src_dir.mkdir()

            paths: list[Path] = []
            # 1: pure-white RGBA sticker PNG
            p_white = src_dir / "item_001.png"
            w_im = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
            ImageDraw.Draw(w_im).ellipse((16, 16, 112, 112), fill=(255, 255, 255, 255))
            w_im.save(p_white, "PNG")
            w_im.close()
            paths.append(p_white)

            # 2: pure-black RGBA sticker PNG
            p_black = src_dir / "item_002.png"
            b_im = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
            ImageDraw.Draw(b_im).rectangle((20, 20, 108, 108), fill=(0, 0, 0, 255))
            b_im.save(p_black, "PNG")
            b_im.close()
            paths.append(p_black)

            # 3: 3-frame animated .gif
            p_gif = src_dir / "item_003.gif"
            gif_frames = [
                Image.new("RGBA", (96, 96), (255, i * 60, 40, 255))
                for i in range(3)
            ]
            gif_frames[0].save(
                p_gif,
                format="GIF",
                save_all=True,
                append_images=gif_frames[1:],
                duration=80,
                loop=0,
            )
            for f in gif_frames:
                f.close()
            paths.append(p_gif)

            # 4: 3-frame animated .webp
            p_webp = src_dir / "item_004.webp"
            webp_frames = [
                Image.new("RGBA", (96, 96), (40, i * 70, 255, 255))
                for i in range(3)
            ]
            webp_frames[0].save(
                p_webp,
                format="WEBP",
                save_all=True,
                append_images=webp_frames[1:],
                duration=80,
                loop=0,
            )
            for f in webp_frames:
                f.close()
            paths.append(p_webp)

            # 5..65: standard colored PNGs
            for idx in range(5, 66):
                p = src_dir / f"item_{idx:03d}.png"
                im = Image.new("RGBA", (80, 80), ((idx * 37) % 255, (idx * 73) % 255, 180, 255))
                im.save(p, "PNG")
                im.close()
                paths.append(p)

            pages = selector.generate_contact_sheets(paths, out_dir)
            self.assertEqual(len(pages), 2)

            p1, p2 = pages
            self.assertEqual(
                (p1.page_num, p1.total_pages, p1.start_index, p1.end_index, p1.item_count),
                (1, 2, 1, 50, 50),
            )
            self.assertEqual(
                (p2.page_num, p2.total_pages, p2.start_index, p2.end_index, p2.item_count),
                (2, 2, 51, 65, 15),
            )
            self.assertTrue(p1.path.exists())
            self.assertTrue(p2.path.exists())
            with Image.open(p1.path) as im1:
                self.assertEqual(im1.format, "PNG")
                self.assertEqual(im1.size, (524, 1072))
            with Image.open(p2.path) as im2:
                self.assertEqual(im2.format, "PNG")
                self.assertEqual(im2.size, (524, 344))

    def test_stream_contact_sheets_160_items_concurrency_placeholder_and_gc(self) -> None:
        import gc
        from modules import selector

        items = list(range(1, 161))
        in_flight = 0
        max_in_flight = 0
        emitted_pages: list[tuple[int, int, int, int, int]] = []
        cell3_center_colors: list[tuple[int, int, int]] = []

        async def _run_test() -> selector.ContactSheetRunStats:
            with tempfile.TemporaryDirectory() as td:
                work_dir = Path(td)

                async def _fetcher(idx: int, item: int, root_dir: Path) -> Path:
                    nonlocal in_flight, max_in_flight
                    in_flight += 1
                    max_in_flight = max(max_in_flight, in_flight)
                    try:
                        await asyncio.sleep(0.01)
                        if idx == 3:
                            raise TimeoutError("simulated timeout")
                        if idx == 7:
                            await asyncio.sleep(0.8)  # hits item_timeout=0.25
                        if idx == 52:
                            raise OSError("simulated network error")
                        p = root_dir / f"item_{idx:03d}.png"
                        if idx == 105:
                            p.write_bytes(b"corrupt-not-an-image")
                            return p
                        im = Image.new("RGBA", (64, 64), ((idx * 29) % 255, 140, 210, 255))
                        im.save(p, "PNG")
                        im.close()
                        return p
                    finally:
                        in_flight -= 1

                async def _on_page(page: selector.ContactSheetPage) -> None:
                    self.assertTrue(page.path.exists())
                    emitted_pages.append(
                        (
                            page.page_num,
                            page.total_pages,
                            page.start_index,
                            page.end_index,
                            page.item_count,
                        )
                    )
                    if page.page_num == 1:
                        # Cell #3 is col=2, row=0 -> cx = 4 + 2*(100+4) = 212, cy = 28 + 4 = 32
                        with Image.open(page.path) as p1:
                            crop = p1.crop((212 + 25, 32 + 25, 212 + 75, 32 + 75))
                            colors = {crop.getpixel((x, y)) for x in range(crop.width) for y in range(crop.height)}
                            cell3_center_colors.extend(list(colors))
                            crop.close()
                    page.path.unlink(missing_ok=True)

                with mock.patch("modules.selector.gc.collect", wraps=gc.collect) as mock_gc:
                    stats = await selector.stream_contact_sheets_async(
                        items,
                        work_dir,
                        _fetcher,
                        _on_page,
                        max_concurrency=3,
                        item_timeout=0.25,
                        gc_interval=10,
                    )
                self.assertGreaterEqual(mock_gc.call_count, 16)
                # Ensure all temp downloads & page files were cleaned up
                leftovers = list(work_dir.iterdir())
                self.assertEqual(leftovers, [], f"Leftover temp files: {leftovers}")
                return stats

        stats = asyncio.run(_run_test())
        self.assertEqual(stats.total_items, 160)
        self.assertEqual(stats.pages_emitted, 4)
        self.assertEqual(stats.failed_items, 4)
        self.assertGreaterEqual(max_in_flight, 2)
        self.assertLessEqual(max_in_flight, 3)
        self.assertEqual(
            emitted_pages,
            [
                (1, 4, 1, 50, 50),
                (2, 4, 51, 100, 50),
                (3, 4, 101, 150, 50),
                (4, 4, 151, 160, 10),
            ],
        )
        # Verify gray '?' placeholder background and crisp '?' glyph pixels are drawn on cell #3
        self.assertIn(selector.PLACEHOLDER_BG[:3], cell3_center_colors)
        self.assertIn(selector.PLACEHOLDER_TEXT[:3], cell3_center_colors)

    def test_format_error_brief_categories(self) -> None:
        from modules import selector

        self.assertIn("Timeout", selector.format_error_brief(TimeoutError("timed out")))
        self.assertIn("MemoryError", selector.format_error_brief(MemoryError()))
        self.assertIn("讀取失敗", selector.format_error_brief(OSError("broken stream")))
        self.assertIn("RuntimeError: boom", selector.format_error_brief(RuntimeError("boom")))


class TestLazyImportsAndIntegration(unittest.TestCase):
    def test_main_does_not_eagerly_import_heavy_modules(self) -> None:
        code = (
            "import sys, main; "
            "heavy = ['curl_cffi', 'parsel', 'bs4', 'numpy', 'rlottie_python', "
            "'modules.wa_converter', 'modules.threads_scraper', 'modules.bg_remover', "
            "'modules.sheet_splitter', 'modules.animator', 'modules.selector', 'modules.line_scraper']; "
            "loaded = [m for m in heavy if m in sys.modules]; "
            "assert not loaded, f'Eagerly imported: {loaded}'; "
            "print('LAZY_OK')"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("LAZY_OK", proc.stdout)

    def test_session_store_ttl_and_tg_video_sticker(self) -> None:
        import converter
        import main

        self.assertIsInstance(main.CONVERSION_SEMAPHORE, asyncio.Semaphore)

        store = main.SessionStore(ttl_seconds=0.01)
        sess = store.create(user_id=42, kind="tg_pack", data={"set_name": "demo"})
        self.assertIsNotNone(store.get(sess.session_id, user_id=42))
        self.assertIsNone(store.get(sess.session_id, user_id=99))  # wrong user rejected
        sess.created_at -= 1.0
        self.assertIsNone(store.get(sess.session_id, user_id=42))  # expired

        sel_store = main.SessionStore(ttl_seconds=60.0)
        s1 = sel_store.create(user_id=77, kind="tg_pack", data={"awaiting_selection": True})
        self.assertEqual(sel_store.get_pending_selection(77).session_id, s1.session_id)
        self.assertIsNone(sel_store.get_pending_selection(88))
        sel_store.clear_pending_selections(77)
        self.assertIsNone(sel_store.get_pending_selection(77))

        # Verify TG regular video sticker conversion (512x512 VP9 <= 256KB, no audio)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            mp4_src = td_path / "clip.mp4"
            webm_dst = td_path / "sticker.webm"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=1.5:size=640x360:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(mp4_src),
                ],
                check=True,
            )
            res = converter.convert_video_to_tg_sticker(mp4_src, webm_dst)
            self.assertTrue(res.ok, f"Issues: {res.issues}")
            self.assertEqual((res.width, res.height), (512, 512))
            self.assertLessEqual(res.size_bytes, 256 * 1024)
            info = converter.probe_video(webm_dst)
            self.assertFalse(info["has_audio"])


class TestTelegramWebmDurationSafety(unittest.TestCase):
    def test_plan_tg_duration_and_validate_strict_cap(self) -> None:
        import converter

        self.assertEqual(converter.plan_tg_duration(2.0)[0], "keep")
        self.assertEqual(converter.plan_tg_duration(2.9)[0], "keep")

        for dur in (2.95, 4.2, 6.0):
            mode, target, speed = converter.plan_tg_duration(dur)
            self.assertEqual(mode, "speedup")
            self.assertAlmostEqual(target, 2.85, places=2)
            self.assertAlmostEqual(speed, dur / 2.85, places=4)

        for dur in (6.1, 9.0):
            mode, target, speed = converter.plan_tg_duration(dur)
            self.assertEqual(mode, "trim")
            self.assertAlmostEqual(target, 2.9, places=2)
            self.assertEqual(speed, 1.0)

        with tempfile.TemporaryDirectory() as td:
            dummy = Path(td) / "dummy.webm"
            dummy.write_bytes(b"0" * 100)
            bad = converter.ConversionResult(
                fmt="video", path=dummy, size_bytes=100, width=100, height=100, duration=3.01
            )
            good = converter.ConversionResult(
                fmt="video", path=dummy, size_bytes=100, width=100, height=100, duration=2.92
            )
            self.assertTrue(converter.validate(bad))
            self.assertEqual(converter.validate(good), [])

    def _extract_last_frame_rgb(self, webm_path: Path, tmp_dir: Path) -> tuple[int, int, int]:
        frame_dir = tmp_dir / f"frames_{webm_path.stem}"
        frame_dir.mkdir(exist_ok=True)
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-c:v", "libvpx-vp9", "-i", str(webm_path),
                str(frame_dir / "f_%04d.png"),
            ],
            check=True,
        )
        frames = sorted(frame_dir.glob("f_*.png"))
        self.assertTrue(frames)
        with Image.open(frames[-1]) as im:
            rgb = im.convert("RGB")
            px = rgb.getpixel((rgb.width // 2, rgb.height // 2))
            rgb.close()
            return px

    def test_video_gif_and_webp_duration_safety(self) -> None:
        import converter
        import main

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)

            # 1) 3.5s MP4 -> speedup (~2.85s) <= 2.95s for both Emoji & Sticker
            mp4_35 = td_path / "src_3_5s.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=3.5:size=240x240:rate=25",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4_35),
                ],
                check=True,
            )
            em_35 = converter.convert_webm(mp4_35, td_path / "em_35.webm")
            st_35 = converter.convert_video_to_tg_sticker(mp4_35, td_path / "st_35.webm")
            self.assertTrue(em_35.ok, em_35.issues)
            self.assertTrue(st_35.ok, st_35.issues)
            self.assertGreaterEqual(em_35.duration or 0.0, 2.5)
            self.assertLessEqual(em_35.duration or 99.0, 2.95)
            self.assertLessEqual(st_35.duration or 99.0, 2.95)
            self.assertIn("加速", " ".join(em_35.notes))

            # 2) 4.2s GIF (first 41 frames red, final frame bright green) -> speedup preserves green tail
            gif_42 = td_path / "src_4_2s.gif"
            gif_frames = [
                Image.new("RGBA", (120, 120), (240, 20, 20, 255))
                for _ in range(41)
            ] + [Image.new("RGBA", (120, 120), (20, 240, 20, 255))]
            gif_frames[0].save(
                gif_42,
                format="GIF",
                save_all=True,
                append_images=gif_frames[1:],
                duration=100,
                loop=0,
            )
            for f in gif_frames:
                f.close()

            em_gif = converter.convert_webm(gif_42, td_path / "em_gif.webm")
            self.assertTrue(em_gif.ok, em_gif.issues)
            self.assertGreaterEqual(em_gif.duration or 0.0, 2.5)
            self.assertLessEqual(em_gif.duration or 99.0, 2.95)
            r_g, g_g, b_g = self._extract_last_frame_rgb(em_gif.path, td_path)
            self.assertGreater(g_g, 160, f"Expected green tail preserved, got {(r_g, g_g, b_g)}")
            self.assertGreater(g_g, r_g + 60)

            # 3) 4.0s Animated WebP (first 39 varied blue frames, final frame bright yellow) -> speedup preserves yellow tail
            webp_40 = td_path / "src_4_0s.webp"
            webp_frames = [
                Image.new("RGBA", (120, 120), (20, 20, 180 + (i % 60), 255))
                for i in range(39)
            ] + [Image.new("RGBA", (120, 120), (240, 240, 20, 255))]
            webp_frames[0].save(
                webp_40,
                format="WEBP",
                save_all=True,
                append_images=webp_frames[1:],
                duration=100,
                loop=0,
            )
            for f in webp_frames:
                f.close()

            em_webp = converter.convert_webm(webp_40, td_path / "em_webp.webm")
            self.assertTrue(em_webp.ok, em_webp.issues)
            self.assertGreaterEqual(em_webp.duration or 0.0, 2.5)
            self.assertLessEqual(em_webp.duration or 99.0, 2.95)
            r_w, g_w, b_w = self._extract_last_frame_rgb(em_webp.path, td_path)
            self.assertGreater(r_w, 160, f"Expected yellow tail preserved, got {(r_w, g_w, b_w)}")
            self.assertGreater(g_w, 160, f"Expected yellow tail preserved, got {(r_w, g_w, b_w)}")
            self.assertLess(b_w, 90, f"Expected yellow tail preserved, got {(r_w, g_w, b_w)}")

            norm_webp = main._animated_webp_to_webm(webp_40, td_path / "norm_webp.webm")
            norm_info = converter.probe_video(norm_webp)
            self.assertLessEqual(norm_info["duration"], 2.95)

            # 4) 7.5s MP4 25fps -> trimmed directly with -t 2.9 (<= 2.95s)
            mp4_75 = td_path / "src_7_5s.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=7.5:size=240x240:rate=25",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4_75),
                ],
                check=True,
            )
            em_75 = converter.convert_webm(mp4_75, td_path / "em_75.webm")
            st_75 = converter.convert_video_to_tg_sticker(mp4_75, td_path / "st_75.webm")
            self.assertTrue(em_75.ok, em_75.issues)
            self.assertTrue(st_75.ok, st_75.issues)
            self.assertLessEqual(em_75.duration or 99.0, 2.95)
            self.assertLessEqual(st_75.duration or 99.0, 2.95)
            self.assertIn("截短", " ".join(em_75.notes))

            # 5) 7.5s low-FPS (5fps) MP4 -> integer fps >= 10 prevents 3.00s rounding!
            mp4_lowfps = td_path / "src_lowfps.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc=duration=7.5:size=160x160:rate=5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4_lowfps),
                ],
                check=True,
            )
            em_low = converter.convert_webm(mp4_lowfps, td_path / "em_low.webm")
            self.assertTrue(em_low.ok, em_low.issues)
            self.assertLessEqual(em_low.duration or 99.0, 2.95)


class TestLineScraper(unittest.TestCase):
    def test_url_detection_and_parsing(self) -> None:
        import main
        from modules import line_scraper

        cases = [
            (
                "送你貼圖 https://line.me/S/sticker/7488/?lang=zh-Hant&utm_source=gnsh_stickerDetail！",
                ("sticker", "7488"),
            ),
            (
                "https://store.line.me/stickershop/product/123456/zh-Hant?from=share",
                ("sticker", "123456"),
            ),
            (
                "https://line.me/S/emoji/?id=5ac1bfd5040ab15980c9b435&lang=zh-Hant",
                ("emoji", "5ac1bfd5040ab15980c9b435"),
            ),
            (
                "https://line.me/S/emoji?lang=ja&id=5ac1bfd5040ab15980c9b435",
                ("emoji", "5ac1bfd5040ab15980c9b435"),
            ),
            (
                "https://store.line.me/emojishop/product/5ac1bfd5040ab15980c9b435/zh-Hant",
                ("emoji", "5ac1bfd5040ab15980c9b435"),
            ),
        ]
        for raw_text, expected in cases:
            extracted_mod = line_scraper.extract_line_url(raw_text)
            extracted_main = main.extract_line_url_light(raw_text)
            self.assertIsNotNone(extracted_mod, raw_text)
            self.assertEqual(extracted_mod, extracted_main)
            self.assertEqual(line_scraper.parse_line_url(extracted_mod), expected)

        for non_line in (
            "https://t.me/addstickers/Brown",
            "https://www.threads.com/@chebbychebs/post/DdJVWGplKaZ",
            "https://example.com/sticker/123",
        ):
            self.assertIsNone(line_scraper.extract_line_url(non_line))
            self.assertIsNone(main.extract_line_url_light(non_line))

    def test_sticker_meta_and_emoji_parsing(self) -> None:
        from modules import line_scraper

        # 1) POPUP pack (hasAnimation may be False while stickerResourceType == POPUP)
        popup_meta = {
            "title": {"en": "Jungle Brown", "zh_TW": "叢林版熊大"},
            "hasAnimation": False,
            "stickerResourceType": "POPUP",
            "stickers": [{"id": 13937750}, {"id": 13937751}],
        }
        popup_res = line_scraper.build_sticker_items_from_meta("7488", popup_meta)
        self.assertEqual(popup_res.title, "叢林版熊大")
        self.assertTrue(popup_res.has_animation)
        self.assertEqual(popup_res.resource_type, "POPUP")
        self.assertEqual(popup_res.total_count, 2)
        self.assertTrue(popup_res.items[0].urls[0].endswith("/13937750/iPhone/sticker_popup.png"))
        self.assertEqual(
            popup_res.items[0].preview_url,
            "https://stickershop.line-scdn.net/stickershop/v1/sticker/13937750/iPhone/sticker@2x.png",
        )

        # 2) ANIMATION pack (prefer zh_Hant / zh_TW over zh_Hans / en)
        anim_meta = {
            "title": {"en": "Mermaid", "zh_Hans": "小美人鱼", "zh_Hant": "小美人魚（繁體）"},
            "hasAnimation": True,
            "stickerResourceType": "ANIMATION",
            "stickers": [{"id": 99001}],
        }
        anim_res = line_scraper.build_sticker_items_from_meta("6437", anim_meta)
        self.assertEqual(anim_res.title, "小美人魚（繁體）")
        self.assertTrue(anim_res.has_animation)
        self.assertIn("iPhone/sticker_animation@2x.png", anim_res.items[0].urls[0])

        # 3) STATIC pack
        static_meta = {
            "title": {"ja": "スタンプ", "en": "Static Pack"},
            "hasAnimation": False,
            "stickerResourceType": "STATIC",
            "stickers": [{"id": 88001}],
        }
        static_res = line_scraper.build_sticker_items_from_meta("1001", static_meta)
        self.assertEqual(static_res.title, "Static Pack")
        self.assertFalse(static_res.has_animation)
        self.assertIn("iPhone/sticker@2x.png", static_res.items[0].urls[0])

        # 4) Emoji store HTML + animated/static sticon URL building
        hex_id = "5ac1bfd5040ab15980c9b435"
        sample_html = f"""
        <html><head>
          <meta property="og:title" content="Face Body &amp; Emotion – LINE表情貼 | LINE STORE" />
        </head><body>
          <img src="https://stickershop.line-scdn.net/sticonshop/v1/product/{hex_id}/iPhone/main.png" />
          <span style="background-image:url(https://stickershop.line-scdn.net/sticonshop/v1/sticon/{hex_id}/iPhone/001_animation.png)"></span>
          <span style="background-image:url(https://stickershop.line-scdn.net/sticonshop/v1/sticon/{hex_id}/iPhone/002.png)"></span>
          <span style="background-image:url(https://stickershop.line-scdn.net/sticonshop/v1/sticon/{hex_id}/iPhone/001.png)"></span>
        </body></html>
        """
        em_title, em_ids, em_anim = line_scraper.parse_emoji_store_html(hex_id, sample_html)
        self.assertEqual(em_title, "Face Body & Emotion")
        self.assertEqual(em_ids, ["001", "002"])
        self.assertTrue(em_anim)
        em_res = line_scraper.build_emoji_items(hex_id, em_ids, title=em_title, is_animated=em_anim)
        self.assertEqual(em_res.total_count, 2)
        self.assertTrue(em_res.items[0].urls[0].endswith("/iPhone/001_animation.png"))
        self.assertTrue(em_res.items[0].preview_url.endswith("/iPhone/001.png"))

    def test_apng_conversion_to_tg_webm_and_wa(self) -> None:
        import converter
        import main
        from modules import wa_converter

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            apng_path = td_path / "line_anim.png"
            frames = [
                Image.new("RGBA", (180, 180), ((i * 6) % 240, 120, 220, 255))
                for i in range(36)
            ]
            frames[0].save(
                apng_path,
                format="PNG",
                save_all=True,
                append_images=frames[1:],
                duration=100,
                loop=0,
            )
            for f in frames:
                f.close()

            self.assertTrue(main._is_animated_pillow(apng_path))
            em_res = converter.convert_webm(apng_path, td_path / "line_emoji.webm")
            st_res = converter.convert_video_to_tg_sticker(apng_path, td_path / "line_sticker.webm")
            wa_res = wa_converter.convert_video_to_wa_webp(apng_path, td_path / "line_wa.webp")

            self.assertTrue(em_res.ok, em_res.issues)
            self.assertTrue(st_res.ok, st_res.issues)
            self.assertLessEqual(em_res.duration or 99.0, 2.95)
            self.assertLessEqual(st_res.duration or 99.0, 2.95)
            self.assertLessEqual(em_res.size_bytes, converter.MAX_FILE_BYTES)
            self.assertLessEqual(st_res.size_bytes, converter.STICKER_VIDEO_MAX_BYTES)
            self.assertTrue(wa_res.is_animated)
            self.assertLessEqual(wa_res.size_bytes, wa_converter.WA_ANIMATED_MAX_BYTES)


class TestCustomPackNamingAndRename(unittest.TestCase):
    def test_title_validation_and_64_char_truncation(self) -> None:
        import emoji_uploader

        # Strips outer whitespace, normalizes tabs/newlines, removes control chars, preserves Unicode/symbols
        res = emoji_uploader.validate_pack_title("  可愛貓咪\n\t🐱 / 2026: Best*\x00\x07  ")
        self.assertEqual(res.title, "可愛貓咪 🐱 / 2026: Best*")
        self.assertFalse(res.truncated)

        # Rejects empty / whitespace / control-only inputs
        for bad in (None, "", "   ", "\n\t  ", "\x00\x01\x7f"):
            with self.assertRaises(emoji_uploader.TitleValidationError):
                emoji_uploader.validate_pack_title(bad)

        # Exact 64 chars passes unmodified
        exact_64 = "貓" * 64
        res_64 = emoji_uploader.validate_pack_title(exact_64)
        self.assertEqual(res_64.title, exact_64)
        self.assertEqual(len(res_64.title), 64)
        self.assertFalse(res_64.truncated)

        # >64 chars truncates cleanly when truncate=True and rejects when truncate=False
        long_unicode = "🌟貓咪" * 30  # 90 chars
        res_trunc = emoji_uploader.validate_pack_title(long_unicode, truncate=True)
        self.assertTrue(res_trunc.truncated)
        self.assertLessEqual(len(res_trunc.title), 64)
        self.assertEqual(res_trunc.title, long_unicode[:64])

        with self.assertRaises(emoji_uploader.TitleValidationError):
            emoji_uploader.validate_pack_title("a" * 65, truncate=False)

    def test_wastickers_filename_sanitization(self) -> None:
        from modules import wa_converter

        # Strips filesystem-unsafe chars while retaining Unicode, spaces, parens, hyphens
        sanitized = wa_converter.sanitize_filename('可愛貓咪 🐱 / 2026: Best*?<>|\\"..ok')
        for bad_ch in '<>:"/\\|?*':
            self.assertNotIn(bad_ch, sanitized)
        self.assertNotIn("..", sanitized)
        self.assertIn("可愛貓咪", sanitized)
        self.assertIn("🐱", sanitized)

        # Fallback for empty or unsafe-only strings
        self.assertEqual(wa_converter.sanitize_filename("///:::**"), "stickers")
        self.assertEqual(wa_converter.sanitize_filename("...."), "stickers")
        self.assertEqual(wa_converter.sanitize_filename("   "), "stickers")

        # Windows reserved names escaped
        self.assertEqual(wa_converter.sanitize_filename("CON"), "CON_pack")
        self.assertEqual(wa_converter.sanitize_filename("nul"), "nul_pack")

        # 64 4-byte emoji (256 UTF-8 bytes) strictly bounded <= max_bytes without broken UTF-8
        emoji_64 = "🥳" * 64
        capped = wa_converter.sanitize_filename(emoji_64, max_bytes=168)
        self.assertLessEqual(len(capped.encode("utf-8")), 168)
        self.assertGreater(len(capped), 0)
        capped.encode("utf-8").decode("utf-8")

    def test_wastickers_multipart_custom_title_and_filename_suffixing(self) -> None:
        from modules import wa_converter

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            src_png = td_path / "base.png"
            im = Image.new("RGBA", (256, 256), (90, 180, 240, 255))
            im.save(src_png, "PNG")
            im.close()

            st_webp = wa_converter.convert_static_to_wa_webp(src_png, td_path / "st.webp")

            # 1) 35 static stickers with Unicode + unsafe chars -> 30 + 5, both title.txt & filenames keep (Part 1)/(Part 2)
            out1 = td_path / "out1"
            out1.mkdir()
            custom_title = "可愛貓咪 🐱 / 2026: Best*"
            packs = wa_converter.build_wastickers_packs(
                [st_webp] * 35,
                output_dir=out1,
                base_title=custom_title,
                author="me",
                pad_short_packs=True,
            )
            self.assertEqual([p.sticker_count for p in packs], [30, 5])
            for idx, pack in enumerate(packs, start=1):
                expected_title = f"{custom_title} (Part {idx})"
                self.assertEqual(pack.title, expected_title)
                self.assertTrue(pack.path.name.endswith(f" (Part {idx}).wastickers"))
                for bad_ch in '<>:"/\\|?*':
                    self.assertNotIn(bad_ch, pack.path.name)
                with zipfile.ZipFile(pack.path, "r") as zf:
                    self.assertEqual(zf.read("title.txt").decode("utf-8"), expected_title)

            # 2) 64-char emoji title across 31 stickers -> [28, 3] and NEVER truncates (Part 1) / (Part 2)
            out2 = td_path / "out2"
            out2.mkdir()
            long_emoji_title = "🥳" * 64
            packs_long = wa_converter.build_wastickers_packs(
                [st_webp] * 31,
                output_dir=out2,
                base_title=long_emoji_title,
                author="me",
                pad_short_packs=True,
            )
            self.assertEqual([p.sticker_count for p in packs_long], [28, 3])
            for idx, pack in enumerate(packs_long, start=1):
                self.assertEqual(pack.title, f"{long_emoji_title} (Part {idx})")
                self.assertTrue(pack.path.name.endswith(f" (Part {idx}).wastickers"))
                self.assertLessEqual(len(pack.path.name.encode("utf-8")), 255)
                with zipfile.ZipFile(pack.path, "r") as zf:
                    self.assertEqual(
                        zf.read("title.txt").decode("utf-8"),
                        f"{long_emoji_title} (Part {idx})",
                    )

    def test_rename_ownership_check_and_end_to_end_flow(self) -> None:
        from types import SimpleNamespace
        from telegram import MessageEntity
        import emoji_uploader
        import main

        self.assertTrue(emoji_uploader.is_owned_by_bot("cat_pack_by_MyTestBot", "MyTestBot"))
        self.assertTrue(emoji_uploader.is_owned_by_bot("cat_pack_by_mytestbot", "@MyTestBot"))
        self.assertFalse(emoji_uploader.is_owned_by_bot("cat_pack_by_OtherBot", "MyTestBot"))
        self.assertFalse(emoji_uploader.is_owned_by_bot("Animals", "MyTestBot"))
        self.assertFalse(emoji_uploader.is_owned_by_bot("_by_MyTestBot", "MyTestBot"))
        self.assertFalse(emoji_uploader.is_owned_by_bot("", "MyTestBot"))
        self.assertFalse(emoji_uploader.is_owned_by_bot("cat_pack_by_MyTestBot", ""))

        async def _run() -> None:
            uid = 99001
            main.SESSIONS.clear_pending_inputs(uid)
            replies: list[str] = []

            async def _reply_text(text: str, **kwargs):
                replies.append(text)
                return SimpleNamespace(text=text)

            bot = mock.MagicMock()
            bot.get_me = mock.AsyncMock(return_value=SimpleNamespace(username="TestStickerBot"))
            bot.get_sticker_set = mock.AsyncMock(
                return_value=SimpleNamespace(
                    name="cat_123_by_TestStickerBot",
                    title="Old Cat Title",
                    sticker_type="custom_emoji",
                )
            )
            bot.get_custom_emoji_stickers = mock.AsyncMock(
                return_value=[SimpleNamespace(set_name="cat_123_by_TestStickerBot")]
            )
            bot.set_sticker_set_title = mock.AsyncMock(return_value=True)
            ctx = SimpleNamespace(bot=bot, args=[], user_data={})

            # Start /rename
            msg = SimpleNamespace(
                text="/rename",
                entities=(),
                caption_entities=(),
                reply_text=_reply_text,
            )
            upd = SimpleNamespace(
                effective_message=msg,
                effective_user=SimpleNamespace(id=uid),
            )
            await main.rename_cmd(upd, ctx)
            self.assertIsNotNone(main.SESSIONS.get_pending_rename(uid))
            self.assertIn("更改貼圖包名稱", replies[-1])

            # 1) Non-owned pack link rejected cleanly without calling set_sticker_set_title
            msg_other = SimpleNamespace(
                text="https://t.me/addstickers/foreign_by_OtherBot",
                entities=(),
                caption_entities=(),
                reply_text=_reply_text,
            )
            await main.on_text(
                SimpleNamespace(effective_message=msg_other, effective_user=SimpleNamespace(id=uid)),
                ctx,
            )
            self.assertIn("無法更改呢個套件嘅名稱", replies[-1])
            self.assertEqual(bot.set_sticker_set_title.await_count, 0)
            self.assertEqual(main.SESSIONS.get_pending_rename(uid).data["rename_step"], "awaiting_pack")

            # 2) Forwarded non-owned sticker also rejected
            msg_foreign_sticker = SimpleNamespace(
                sticker=SimpleNamespace(set_name="foreign_pack"),
                reply_text=_reply_text,
            )
            await main.on_sticker(
                SimpleNamespace(effective_message=msg_foreign_sticker, effective_user=SimpleNamespace(id=uid)),
                ctx,
            )
            self.assertIn("無法更改呢個套件嘅名稱", replies[-1])
            self.assertEqual(bot.set_sticker_set_title.await_count, 0)

            # 3) Custom Emoji entity from a bot-owned pack resolves via get_custom_emoji_stickers
            ce_ent = SimpleNamespace(type=MessageEntity.CUSTOM_EMOJI, custom_emoji_id="emoji_id_77")
            msg_ce = SimpleNamespace(
                text="😺",
                entities=(ce_ent,),
                caption_entities=(),
                reply_text=_reply_text,
            )
            await main.on_text(
                SimpleNamespace(effective_message=msg_ce, effective_user=SimpleNamespace(id=uid)),
                ctx,
            )
            bot.get_custom_emoji_stickers.assert_awaited_once_with(["emoji_id_77"])
            self.assertEqual(main.SESSIONS.get_pending_rename(uid).data["rename_step"], "awaiting_title")
            self.assertIn("Old Cat Title", replies[-1])

            # 4) Send new custom title (>64 chars auto-truncated cleanly)
            new_raw_title = "🌟我的超級可愛貓咪包 " + ("喵" * 60)
            msg_new_title = SimpleNamespace(
                text=new_raw_title,
                entities=(),
                caption_entities=(),
                reply_text=_reply_text,
            )
            await main.on_text(
                SimpleNamespace(effective_message=msg_new_title, effective_user=SimpleNamespace(id=uid)),
                ctx,
            )
            expected_title = emoji_uploader.validate_pack_title(new_raw_title, truncate=True).title
            bot.set_sticker_set_title.assert_awaited_once_with(
                name="cat_123_by_TestStickerBot",
                title=expected_title,
            )
            self.assertIsNone(main.SESSIONS.get_pending_rename(uid))
            self.assertIn("https://t.me/addemoji/cat_123_by_TestStickerBot", replies[-1])

            main.SESSIONS.clear_pending_inputs(uid)

        asyncio.run(_run())

    def test_custom_title_step_fast_path_and_custom_reply(self) -> None:
        from types import SimpleNamespace
        import main

        store = main.SessionStore(ttl_seconds=60.0)
        s_t = store.create(user_id=55, kind="threads", data={"awaiting_title": True})
        s_r = store.create(user_id=55, kind="rename", data={"rename_step": "awaiting_pack"})
        self.assertEqual(store.get_pending_title(55).session_id, s_t.session_id)
        self.assertEqual(store.get_pending_rename(55).session_id, s_r.session_id)
        store.clear_pending_inputs(55)
        self.assertIsNone(store.get_pending_title(55))
        self.assertIsNone(store.get_pending_rename(55))

        async def _run() -> None:
            uid = 99002
            main.SESSIONS.clear_pending_inputs(uid)
            edited_calls: list[tuple[str, object]] = []
            replied_texts: list[str] = []

            class _FakeMsg:
                async def edit_text(self, text: str, **kwargs):
                    edited_calls.append((text, kwargs.get("reply_markup")))
                    return SimpleNamespace(text=text)

                async def reply_text(self, text: str, **kwargs):
                    replied_texts.append(text)
                    return _FakeMsg()

            def _make_query(data_str: str):
                return SimpleNamespace(
                    data=data_str,
                    from_user=SimpleNamespace(id=uid),
                    message=_FakeMsg(),
                    answer=mock.AsyncMock(),
                )

            # Create one session per prefix (tg, th, up, ln)
            s_tg = main.SESSIONS.create(
                user_id=uid,
                kind="tg_pack",
                data={"set_name": "orig_pack", "title": "Orig Pack", "total": 10},
            )
            s_th = main.SESSIONS.create(
                user_id=uid,
                kind="threads",
                data={"op_username": "alice", "shortcode": "AbC1", "items": [{"media_type": "video"}], "image_count": 0, "video_count": 1, "main_post_count": 1, "self_reply_count": 0},
            )
            s_up = main.SESSIONS.create(
                user_id=uid,
                kind="upload",
                data={"file_id": "f1", "title": "my_grid", "width": 500, "height": 500, "split_mode": "no", "bg_mode": "local", "anim_mode": "static"},
            )
            s_ln = main.SESSIONS.create(
                user_id=uid,
                kind="line",
                data={"kind": "emoji", "product_id": "hex1", "title": "LineCute", "url": "https://line.me", "has_animation": True, "total_count": 2, "items": [{"item_id": "001"}]},
            )

            ctx = SimpleNamespace(bot=mock.MagicMock(), user_data={})

            # 1) Selecting output triggers custom title prompt (not conversion) across all 4 flows
            for cb_data in (
                f"tg:{s_tg.session_id}:emoji",
                f"th:{s_th.session_id}:out:wa",
                f"up:{s_up.session_id}:out:tg_sticker",
                f"ln:{s_ln.session_id}:out:tg_emoji",
            ):
                edited_calls.clear()
                await main.on_callback(
                    SimpleNamespace(callback_query=_make_query(cb_data)),
                    ctx,
                )
                text_shown, markup = edited_calls[-1]
                btn_texts = [btn.text for row in markup.inline_keyboard for btn in row]
                self.assertIn("✅ 用預設名直接整", btn_texts)
                self.assertIn("✏️ 自訂名稱", btn_texts)
                self.assertIn("預設貼圖包名稱", text_shown)

            # 2) Fast-path button ("title:default") invokes conversion immediately with custom_title=None
            with mock.patch("main._execute_tg_pack_conversion", new_callable=mock.AsyncMock) as mock_tg_exec:
                await main.on_callback(
                    SimpleNamespace(callback_query=_make_query(f"tg:{s_tg.session_id}:title:default")),
                    ctx,
                )
                mock_tg_exec.assert_awaited_once()
                self.assertIsNone(s_tg.data.get("custom_title"))

            # 3) Custom title button ("title:custom") sets awaiting_title=True, text reply passes custom title verbatim
            await main.on_callback(
                SimpleNamespace(callback_query=_make_query(f"ln:{s_ln.session_id}:title:custom")),
                ctx,
            )
            self.assertTrue(s_ln.data.get("awaiting_title"))
            self.assertEqual(main.SESSIONS.get_pending_title(uid).session_id, s_ln.session_id)

            with mock.patch("main.run_line_conversion", new_callable=mock.AsyncMock) as mock_ln_run:
                msg_title = _FakeMsg()
                msg_title.text = "  超得意自訂包 🐣  "
                await main.on_text(
                    SimpleNamespace(effective_message=msg_title, effective_user=SimpleNamespace(id=uid)),
                    ctx,
                )
                mock_ln_run.assert_awaited_once()
                self.assertEqual(s_ln.data.get("custom_title"), "超得意自訂包 🐣")
                self.assertFalse(s_ln.data.get("awaiting_title"))

            # 4) Replying "cancel" while awaiting custom title cancels cleanly without starting conversion
            await main.on_callback(
                SimpleNamespace(callback_query=_make_query(f"th:{s_th.session_id}:title:custom")),
                ctx,
            )
            with mock.patch("main.run_threads_conversion", new_callable=mock.AsyncMock) as mock_th_run:
                msg_cancel = _FakeMsg()
                msg_cancel.text = "cancel"
                await main.on_text(
                    SimpleNamespace(effective_message=msg_cancel, effective_user=SimpleNamespace(id=uid)),
                    ctx,
                )
                mock_th_run.assert_not_awaited()
                self.assertIsNone(main.SESSIONS.get(s_th.session_id, uid))
                self.assertIn("已取消", replied_texts[-1])

            main.SESSIONS.clear_pending_inputs(uid)
            for s in (s_tg, s_th, s_up, s_ln):
                main.SESSIONS.delete(s.session_id)

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
