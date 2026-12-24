# syntax=docker/dockerfile:1
# Office to PDF with x2t from ONLYOFFICE Docs 10.0.0.1 (AGPL-3.0). The program and its support files are copied
# unmodified; only files this conversion never reads are left out. Source links: /licenses on the website.
FROM onlyoffice/documentserver@sha256:ca17889f10b11141cc6441836aebdd2835cf3e1b49681b2fd6e155c94b7850b3 AS docs
RUN set -e; D=/var/www/onlyoffice/documentserver; \
	mkdir -p /pick/dicts /pick/licenses; \
	cd $D/dictionaries && find . -type f -name 'hyph_*.dic' -exec cp --parents {} /pick/dicts/ \; ; \
	cp -a $D/sdkjs /pick/sdkjs; \
	rm -rf /pick/sdkjs/pdf /pick/sdkjs/visio /pick/sdkjs/common/Images /pick/sdkjs/common/spell; \
	find /pick/sdkjs -type f \( -name '*_ie.js' -o -name 'sdk-all.bin' \) -delete; \
	find $D -maxdepth 3 -type f \( -iname 'LICENSE*' -o -iname '3rd-Party*' \) -exec cp --parents {} /pick/licenses/ \;

# Stand-ins for the Japanese fonts of Word
FROM ubuntu:22.04 AS fonts
RUN apt-get update \
	&& DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
		python3-fonttools fonts-noto-cjk fonts-ipafont-mincho fonts-ipafont-gothic \
	&& rm -rf /var/lib/apt/lists/*
COPY word_fonts.py /app/word_fonts.py
RUN python3 /app/word_fonts.py /fonts /usr/share/fonts

# Which letters the glyphs of the Hebrew, Arabic and Burmese fonts stand for. The same fonts as in the last stage.
FROM fonts AS letters
RUN apt-get update \
	&& DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
		fonts-liberation fonts-dejavu-core fonts-crosextra-carlito fonts-crosextra-caladea \
		fonts-opensymbol fonts-symbola fonts-noto-core \
	&& rm -rf /var/lib/apt/lists/*
COPY pdf_update.py pdf_letters.py letter_tables.py /app/
RUN python3 /app/letter_tables.py /usr/share/fonts /letters

FROM ubuntu:22.04
RUN apt-get update \
	&& DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
		python3 libstdc++6 libgcc-s1 libxml2 libssl3 libcurl4 libicu70 libfontconfig1 libfreetype6 \
		fonts-liberation fonts-dejavu-core fonts-crosextra-carlito fonts-crosextra-caladea \
		fonts-opensymbol fonts-symbola fonts-noto-core fonts-noto-cjk \
	&& rm -rf /var/lib/apt/lists/* \
	&& useradd -u 1000 -M office \
	&& install -d -o office /run/office
# Reads and writes the container format of old Word files
RUN apt-get update \
	&& DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3-olefile \
	&& rm -rf /var/lib/apt/lists/*
# As wide and as high as MS Mincho and MS Gothic, so Japanese text fits in its cells (IPA Font License)
RUN apt-get update \
	&& DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
		fonts-ipafont-mincho fonts-ipafont-gothic \
	&& rm -rf /var/lib/apt/lists/*
ENV D=/var/www/onlyoffice/documentserver
ENV LD_LIBRARY_PATH=$D/server/FileConverter/bin
COPY --from=docs $D/server/FileConverter/bin/ $D/server/FileConverter/bin/
COPY --from=docs $D/server/tools/allfontsgen /usr/local/bin/allfontsgen
COPY --from=docs $D/web-apps/vendor/xregexp/ $D/web-apps/vendor/xregexp/
COPY --from=docs /pick/sdkjs/ $D/sdkjs/
COPY --from=docs /pick/dicts/ $D/dictionaries/
COPY --from=docs /pick/licenses/ /licenses/
COPY --from=fonts /fonts/ /usr/share/fonts/pdfumi/
COPY japanese_fonts.py /app/japanese_fonts.py
# Index the installed fonts, so x2t finds them
RUN mkdir -p $D/core-fonts /tmp/a /tmp/b \
	&& HOME=/tmp allfontsgen --input=$D/core-fonts --use-system=true --use-system-user-fonts=false \
		--allfonts=$D/server/FileConverter/bin/AllFonts.js --selection=$D/server/FileConverter/bin/font_selection.bin \
		--allfonts-web=/tmp/web.js --images=/tmp/a --output-web=/tmp/b \
	&& python3 /app/japanese_fonts.py $D/server/FileConverter/bin/AllFonts.js \
	&& rm -rf /tmp/*
COPY --from=letters /letters/ /app/letters/
COPY server.py old_word.py old_sheet.py sheet_pages.py tall_rows.py word_pages.py slides.py \
	rtl_tables.py pdf_letters.py pdf_update.py /app/
USER office
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD ["python3", "/app/server.py", "ping"]
CMD ["python3", "-u", "/app/server.py"]
