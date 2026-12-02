#!/usr/bin/env python3
"""Aba Frases da página web: frases só com palavras dominadas e notas 5 → 6.

Uso: python -m unittest test_web_frases
"""

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib import error as urlerror, request as urlrequest

import collection_builder as cb
import subrim_server
import web_api
import word_vocab

MASTERED = frozenset({"我", "知道", "你", "好"})


def linha(n, zh, pares, nota=None, fim="\n"):
    cols = [str(n), f"{n}.000s", f"{n}.900s", zh, json.dumps(pares, ensure_ascii=False), "pt"]
    return "\t".join(cols + ([] if nota is None else [str(nota)])) + fim


WO = ["我 (wǒ): eu", "知道 (zhīdào): saber"]
NI = ["你 (nǐ): você", "好 (hǎo): bem"]
EP1 = (linha(1, "我知道。", WO, fim="\r\n")
       + linha(2, "你好！", NI, 5)
       + linha(3, "你知道", ["你 (nǐ): você", "知道"], 7)     # nota do manager
       + linha(4, "我喜歡你", WO + ["喜歡 (xǐhuān): gostar"])   # não dominada
       + linha(5, "我不好", ["我 (wǒ): eu", "好 (hǎo): bem"])   # array incompleto
       + linha(6, "♪", ["♪"])
       + linha(7, "我喜歡", ["我 (wǒ): eu", "喜歡"]))           # nua não é dominada
EP2 = linha(1, "我知道", WO) + linha(2, "我知道...", WO, 8) + linha(3, "我", ["我 (wǒ): eu"], 6)


class FrasesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.wh = Path(tmp.name)
        for nome, texto in (("ep1", EP1), ("ep2", EP2)):
            (self.wh / f"{nome}_base.txt").write_bytes(texto.encode("utf-8"))
            (self.wh / "frames" / nome).mkdir(parents=True)
            (self.wh / "frames" / nome / "line0001.jpg").write_bytes(b"x")
        self.mastered = MASTERED
        for alvo, attr, valor in (
                (cb, "WAREHOUSE", self.wh), (cb, "FRAMES", self.wh / "frames"),
                (cb, "FRAMES_PERIODS", self.wh / "frames_periods"),
                (web_api, "_dominadas", None),
                (word_vocab, "mastered_words", lambda force=False: self.mastered)):
            p = mock.patch.object(alvo, attr, valor)
            p.start()
            self.addCleanup(p.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), subrim_server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def req(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        try:
            with urlrequest.urlopen(urlrequest.Request(self.url + path, data=data)) as r:
                return r.status, json.loads(r.read())
        except urlerror.HTTPError as e:
            return e.code, json.loads(e.read())

    def keys(self):
        return sorted(f["key"] for f in self.req("/web/frases?seed=a")[1]["frases"])

    def notas(self, asset):
        linhas = (self.wh / f"{asset}_base.txt").read_bytes().decode("utf-8").splitlines()
        return [cb.parse_nota(c[6]) if len(c) > 6 else None for c in (x.split("\t") for x in linhas)]

    def test_so_dominadas_com_nota_5_ou_indefinida_sem_repetir(self):
        self.assertEqual(self.keys(), ["你好", "我知道"])

    def test_vista_grava_5_so_no_frame_e_so_se_indefinida(self):
        self.keys()
        self.assertEqual(self.req("/web/frases/ep1/1/vista", {"chinese": "我知道。"}), (200, {"changed": 1}))
        self.assertEqual(self.req("/web/frases/ep1/3/vista", {"chinese": "你知道"}), (200, {"changed": 0}))
        self.assertEqual(self.notas("ep1"), [5, 5, 7, None, None, None, None])
        self.assertEqual(self.notas("ep2"), [None, 8, 6])
        self.assertEqual(self.keys(), ["你好", "我知道"])   # vista continua no carrossel

    def test_acerto_grava_6_nas_repetidas_e_preserva_o_resto(self):
        self.keys()
        self.assertEqual(self.req("/web/frases/ep1/1/acerto", {"chinese": "我知道。"}), (200, {"changed": 2}))
        self.assertEqual(self.notas("ep1"), [6, 5, 7, None, None, None, None])
        self.assertEqual(self.notas("ep2"), [6, 8, 6])
        self.assertEqual(self.keys(), ["你好"])
        antes = EP1.encode("utf-8").splitlines(keepends=True)
        depois = (self.wh / "ep1_base.txt").read_bytes().splitlines(keepends=True)
        self.assertEqual(depois[0], antes[0][:-2] + b"\t6\r\n")
        self.assertEqual(depois[1:], antes[1:])

    def test_nota_dada_no_manager_depois_da_carga_fica(self):
        self.keys()
        cb.set_notes("ep1", {1: 9})
        self.req("/web/frases/ep1/1/acerto", {"chinese": "我知道。"})
        self.assertEqual(self.notas("ep1")[0], 9)
        self.assertEqual(self.notas("ep2")[0], 6)

    def test_linha_que_mudou_de_frase_nao_recebe_nota(self):
        self.assertEqual(cb.set_notes("ep1", {1: 6}, expect={1: "outra"}), 0)
        self.keys()
        self.assertEqual(self.req("/web/frases/ep1/1/vista", {"chinese": "outra"})[0], 404)
        self.assertEqual(self.req("/web/frases/ep1/1/acerto", {"chinese": "喜歡"})[0], 404)

    def test_lotes_nao_pulam_nem_repetem_com_acerto_no_meio(self):
        with mock.patch.object(web_api, "FRASES_LOTE", 1):
            _, p1 = self.req("/web/frases?seed=z")
            self.assertEqual(p1["total"], 2)
            f = p1["frases"][0]
            self.req(f"/web/frases/{f['asset']}/{f['line']}/acerto", {"chinese": f["chinese"]})
            _, p2 = self.req("/web/frases?seed=z&after=" + p1["next"])
        self.assertIsNone(p2["next"])
        self.assertEqual({f["key"], p2["frases"][0]["key"]}, {"你好", "我知道"})

    def test_word_api_fora_502(self):
        self.mastered = frozenset()
        self.assertEqual(self.req("/web/frases?seed=a")[0], 502)


if __name__ == "__main__":
    unittest.main()
