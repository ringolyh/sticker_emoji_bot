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


class TestLazyImportsAndIntegration(unittest.TestCase):
    def test_main_does_not_eagerly_import_heavy_modules(self) -> None:
        code = (
            "import sys, main; "
            "heavy = ['curl_cffi', 'parsel', 'bs4', 'numpy', 'rlottie_python', "
            "'modules.wa_converter', 'modules.threads_scraper', 'modules.bg_remover']; "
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
