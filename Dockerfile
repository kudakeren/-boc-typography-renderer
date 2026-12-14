FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir Pillow==12.3.0
RUN mkdir -p /fonts && python -c "import urllib.request; base='https://raw.githubusercontent.com/google/fonts/7085eb89a950e85db5b166b7a58d414544b4140c/ofl/poppins/'; [urllib.request.urlretrieve(base+f,'/fonts/'+f) for f in ('Poppins-Bold.ttf','Poppins-Regular.ttf','Poppins-SemiBold.ttf','OFL.txt')]"
COPY server.py /app/server.py
ENV FONT_DIR=/fonts
USER 10001:10001
EXPOSE 10000
CMD ["python", "-u", "/app/server.py"]
