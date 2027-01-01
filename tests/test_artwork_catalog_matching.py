import pytest
from game_archive_manager.library.artwork_providers import (
    CoverCandidate,CoverQuery,ArtworkResolver,exact_cover,AmbiguousCover)

def cover(title,region,suffix,platform="GBA",edition="",source_id=""):
    return CoverCandidate("Fixture",title,platform,edition,region,"https://example.test/"+suffix,source_id)

def test_preferred_region_is_opt_in_and_does_not_override_explicit_identity():
    q=CoverQuery("Puzzle","GBA")
    us=cover("Puzzle","USA","us")
    eu=cover("Puzzle","Europe","eu")
    with pytest.raises(AmbiguousCover): exact_cover(q,[us,eu])
    assert exact_cover(q,[us,eu],preferred_regions=("USA","World","Europe"))==us
    assert exact_cover(CoverQuery("Puzzle","GBA",region="Europe"),[us,eu],preferred_regions=("USA",))==eu
    with pytest.raises(AmbiguousCover): exact_cover(q,[us,cover("Puzzle","USA","other")],preferred_regions=("USA",))
    assert exact_cover(q,[us,cover("Puzzle","USA, Europe","combined")],preferred_regions=("USA",))==us

def test_catalog_spelling_is_conservative_and_exact_precedes_normalized():
    q=CoverQuery("The Legend: Pokemon","GBA")
    a=cover("Legend, The - Pok\u00e9mon","USA","a")
    assert exact_cover(q,[a]) is None
    assert exact_cover(q,[a],catalog_spelling=True)==a
    other=cover("The Legend: Pokemon","Europe","exact")
    assert exact_cover(q,[a,other],catalog_spelling=True,preferred_regions=("USA",))==other
    assert exact_cover(q,[cover("The Legend Pokemon Demo","USA","demo")],catalog_spelling=True) is None
    assert exact_cover(q,[cover("The Legend Pokemon","USA","ps2",platform="PS2")],catalog_spelling=True) is None
    assert exact_cover(q,[cover("The Legend Pokemon","USA","special",edition="Special")],catalog_spelling=True) is None
    with pytest.raises(AmbiguousCover):
        exact_cover(q,[a,cover("The Legend - Pokemon","Europe","b")],catalog_spelling=True,preferred_regions=("USA",))

def test_resolver_fetches_one_selected_candidate_and_never_unapproved_cover():
    us=cover("Puzzle","USA","us"); eu=cover("Puzzle","Europe","eu")
    class Provider:
        name="Fixture"
        def candidates(self,query): return [eu,us]
    calls=[]
    resolver=ArtworkResolver([Provider()],lambda url,**kw:calls.append(url) or b"image",preferred_regions=("USA",))
    assert resolver.retrieve(CoverQuery("Puzzle","GBA"),allow_candidate=lambda c:True).candidate==us
    assert calls==[us.url]
    calls.clear()
    assert resolver.retrieve(CoverQuery("Puzzle","GBA"),allow_candidate=lambda c:False).status=="unavailable"
    assert calls==[]


def test_index_preserves_exact_identity_and_ambiguity_with_large_catalog():
    from game_archive_manager.library.artwork_providers import _CoverIndex
    rows = [cover(f"Unrelated {i}", "USA", str(i)) for i in range(6000)]
    rows.extend([cover("Legend, The - Pok\u00e9mon", "USA", "fallback"),
                 cover("The Legend: Pokemon", "Europe", "eu",source_id="E"),
                 cover("The Legend: Pokemon", "USA", "us",source_id="U"),
                 cover("The Legend: Pokemon", "USA", "special",edition="Special"),
                 cover("The Legend Pokemon Demo", "USA", "demo")])
    index = _CoverIndex(rows)
    for q in (CoverQuery("The Legend: Pokemon","GBA"),
              CoverQuery("The Legend: Pokemon","GBA",region="USA"),
              CoverQuery("The Legend: Pokemon","GBA",source_id="E"),
              CoverQuery("The Legend Pokemon","GBA"),
              CoverQuery("The Legend: Pokemon","GBA",edition="Special"),
              CoverQuery("Unrelated 32","GBA"),
              CoverQuery("Not present","GBA")):
        for spelling in (False,True):
            matches=index.matching(q,spelling)
            assert len(matches)<=3
            for regions in ((),("USA","Europe")):
                kw=dict(preferred_regions=regions,catalog_spelling=spelling)
                try:
                    expected=exact_cover(q,rows,**kw)
                except AmbiguousCover:
                    with pytest.raises(AmbiguousCover):
                        exact_cover(q,matches,**kw)
                else:
                    assert exact_cover(q,matches,**kw)==expected


def test_libretro_and_gametdb_reuse_matching_indexes(monkeypatch):
    from game_archive_manager.library.artwork_providers import (
        LibretroProvider, GameTDBProvider, GameTDBEntry)
    for provider,platform,rows in (
            (LibretroProvider(lambda *a,**k:pytest.fail("unexpected network")),"GBA",
             [cover("First","USA","a"),cover("Second","USA","b")]),
            (GameTDBProvider([GameTDBEntry("ABC123","First","Wii","USA"),
                             GameTDBEntry("DEF456","Second","Wii","USA")]),"Wii",None)):
        calls=[]
        original=provider.candidates
        def candidates(q):
            calls.append(q.title)
            return rows if rows is not None else original(q)
        monkeypatch.setattr(provider,"candidates",candidates)
        fetched=[]
        resolver=ArtworkResolver([provider],lambda url,**kw:fetched.append(url) or b"image",
                                 catalog_spelling=True)
        for title in ("First","Second","Unknown","First"):
            result=resolver.retrieve(CoverQuery(title,platform))
            assert result.status==("unavailable" if title=="Unknown" else "candidate")
        assert calls==["First"]
        assert len(fetched)==3 and fetched[0]==fetched[-1]



@pytest.mark.parametrize("code,allow_upstream,expected",[
    (404,True,"candidate"),(404,False,"unavailable"),
    (403,True,"unavailable"),(429,True,"unavailable"),
])
def test_libretro_cdn_missing_exact_upstream_requires_separate_permission(code,allow_upstream,expected):
    from urllib.error import HTTPError
    from game_archive_manager.library.artwork_providers import LibretroProvider
    from game_archive_manager.library.application_profiles import default_artwork_settings,_rules
    rules=_rules(default_artwork_settings()["rules"])
    calls=[]
    def fetch(url,*,max_bytes):
        calls.append(url)
        assert any(rule.permits(url) for rule in rules)
        if url.endswith("/"):
            return b'<a href="Exact%20Game%20%28USA%29.png">x</a>'
        if "thumbnails.libretro.com" in url:
            raise HTTPError(url,code,"fixture",{},None)
        assert url=="https://raw.githubusercontent.com/libretro-thumbnails/Nintendo_-_Game_Boy_Advance/master/Named_Boxarts/Exact%20Game%20%28USA%29.png"
        return b"image"
    lib=LibretroProvider(fetch)
    result=ArtworkResolver([lib],fetch).retrieve(CoverQuery("Exact Game","GBA",region="USA"),
        allow_candidate=lambda c:allow_upstream or "thumbnails.libretro.com" in c.url)
    assert result.status==expected
    assert len(calls)==(3 if expected=="candidate" else 2)
    if expected=="candidate":
        assert result.candidate.url==calls[-1] and result.candidate.title=="Exact Game"
        assert result.candidate.region=="USA" and result.candidate.platform=="GBA"


def test_upstream_candidate_does_not_accept_unsafe_paths_or_raw_recursion():
    from game_archive_manager.library.artwork_providers import LibretroProvider
    from dataclasses import replace
    base="https://thumbnails.libretro.com/Nintendo%20-%20Game%20Boy%20Advance/Named_Boxarts/"
    candidate=CoverCandidate("Libretro","Exact Game","GBA","","USA",base+"Exact%20Game%20%28USA%29.png")
    lib=LibretroProvider(lambda *a,**k:pytest.fail("unexpected network"))
    alternate=lib.upstream_candidate(candidate)
    assert alternate is not None and lib.upstream_candidate(alternate) is None
    for suffix in ("../other.png","%2e%2e%2fother.png","bad%5Cname.png","foo%252Fbar.png","bad%00name.png","foo.png?x=1"):
        assert lib.upstream_candidate(replace(candidate,url=base+suffix)) is None

def test_libretro_sanitized_ampersand_and_explicit_platform_annotation():
    from dataclasses import replace
    from game_archive_manager.library.artwork_providers import _CoverIndex
    candidate = replace(cover("Game _ Watch Gallery 4", "USA", "sanitized"), provider="Libretro")
    other = replace(candidate, provider="Fixture")
    demo = replace(candidate, title="Game _ Watch Gallery 4 Demo")
    q = CoverQuery("Game & Watch Gallery 4 (GBA version)", "GBA")
    index = _CoverIndex([candidate, other, demo])
    assert exact_cover(q, [candidate], catalog_spelling=True) == candidate
    assert exact_cover(q, index.matching(q, True), catalog_spelling=True) == candidate
    assert exact_cover(q, [other, demo], catalog_spelling=True) is None
    assert exact_cover(q, [candidate]) is None
    assert exact_cover(replace(q, title="Game & Watch Gallery 4 (PS2 version)"),
                       [candidate], catalog_spelling=True) is None
    assert exact_cover(replace(q, edition="Special"), [candidate], catalog_spelling=True) is None
    assert exact_cover(replace(q, title="Game & Watch Gallery 4 (fan translation)"),
                       [candidate], catalog_spelling=True) is None
    exact = replace(candidate, title=q.title, url="https://example.test/exact")
    assert exact_cover(q, [candidate, exact], catalog_spelling=True) == exact
    competing = replace(candidate, title="Game and Watch Gallery 4", url="https://example.test/other")
    with pytest.raises(AmbiguousCover):
        exact_cover(q, [candidate, competing], catalog_spelling=True)
