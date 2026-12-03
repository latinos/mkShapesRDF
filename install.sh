#!/bin/bash

sourceCommand="echo 'first source of start.sh'"
LCG_VIEW=""

env=$(hostname)

OS=$(grep "^CPE_NAME=" /etc/os-release | cut -d= -f2- | tr -d '"')
echo "OS ""$OS"

echo "Custom install ""$1"

if [ -z "$1" ]; then
    if [[ "$OS" == *"centos:7"* ]]; then
        echo centos7
        LCG_VIEW="/cvmfs/sft.cern.ch/lcg/views/LCG_105/x86_64-centos7-gcc11-opt"
        sourceCommand="$sourceCommand""; source ${LCG_VIEW}/setup.sh"
    elif [[ "$OS" == *"linux:9"* ]]; then
        echo el9
        LCG_VIEW="/cvmfs/sft.cern.ch/lcg/views/LCG_109/x86_64-el9-gcc13-opt"
        sourceCommand="$sourceCommand""; source ${LCG_VIEW}/setup.sh"
    else
        echo "$OS"" not supported"
        exit 1
    fi
elif [ "$1" == "docker" ]; then
    sourceCommand="export LD_LIBRARY_PATH=$(root-config --libdir):$(pwd)/xrdfs_locallib/lib:/.singularity.d/libs"
else
    echo "$1"" custom install not supported"
    exit 1
fi

echo "sourceCommand"
echo "$sourceCommand"
eval "$sourceCommand"

if [ -n "$LCG_VIEW" ]; then
    export CMAKE_PREFIX_PATH="${LCG_VIEW}:${CMAKE_PREFIX_PATH}"
fi

if [ "$1" == "docker" ]; then
    ln -s /usr/bin/python3 /usr/bin/python
    which python
    python --version
fi

python -m venv --system-site-packages myenv
pyversion=$(ls ${PWD}/myenv/lib64)
local_python_path=${PWD}/myenv/lib64/$pyversion/site-packages
export PYTHONPATH=$local_python_path:$PYTHONPATH
source myenv/bin/activate

if [ "$1" == "docker" ]; then
    python -m pip --version
    python -m pip install --upgrade pip
    python -m pip --version
fi

which python
python --version
python -m pip --version

# Install mkShapesRDF without overwriting the LCG packages
python -m pip install --no-cache-dir --no-build-isolation --no-deps -e .

# Install CMSJMECalculators considering the LCG + myenv environment without correctionlib from PyPI
python -m pip install --no-cache-dir --no-build-isolation --no-deps "git+https://gitlab.cern.ch/cms-analysis/general/CMSJMECalculators.git"

# Check that correctionlib and CMSJMECalculators are aligned
python -c "import CMSJMECalculators, correctionlib; print('OK:', correctionlib.__version__, correctionlib.__file__)"

cd utils
mkdir -p bin

cd src && c++ hadd.cxx -o hadd2 $(root-config --cflags --libs) && cd .. && mv src/hadd2 bin/hadd2

if [ $? -ne 0 ]; then
    echo "Failed compiling hadd"
    exit 1
fi
cd ..

CMAKE_EXPORT_LINE=""
if [ -n "$LCG_VIEW" ]; then
    CMAKE_EXPORT_LINE="export CMAKE_PREFIX_PATH=\"${LCG_VIEW}:\${CMAKE_PREFIX_PATH}\""
fi

cat <<EOF > start.sh
#!/bin/bash
$sourceCommand
source `pwd`/myenv/bin/activate
$CMAKE_EXPORT_LINE
export STARTPATH=`pwd`/start.sh
export PYTHONPATH=$local_python_path:\$PYTHONPATH
export PATH=`pwd`/utils/bin:\$PATH
EOF

chmod +x start.sh

mkdir -p mkShapesRDF/processor/data/jsonpog-integration
cp -r /cvmfs/cms.cern.ch/rsync/cms-nanoAOD/jsonpog-integration/POG mkShapesRDF/processor/data/jsonpog-integration/
